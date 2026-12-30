"""Regression tests for bugs found reviewing src/axon/ui/."""
from __future__ import annotations

from types import SimpleNamespace

from axon.ui.theme import display_width

EVIL = "\x1b]0;PWNED\x07"          # an OSC title-set sequence: must never reach the terminal raw


def _clean_of_injection(text: str) -> bool:
    return "\x1b]0;" not in text and "\x07" not in text


def test_turn_footer_error_is_sanitized(capsys):
    from axon.ui.render import Renderer
    r = Renderer()
    r.turn_footer(0, SimpleNamespace(input=0, output=0), 0.0, 1.0, stop_reason="error", error=f"boom {EVIL} end")
    out = capsys.readouterr().out
    assert "boom" in out and _clean_of_injection(out)


def test_error_box_is_sanitized():
    from axon.ui.render import render_error_box
    assert _clean_of_injection(render_error_box(f"T{EVIL}", f"bad {EVIL}"))


def test_subagent_transcript_line_with_ellipsis_is_sanitized(capsys):
    from axon.ui.render import render_subagent_transcript
    task = SimpleNamespace(status="completed", index=1, title="t", prompt="p", steps=1, max_steps=5, elapsed_s=1.0,
                           tokens_consumed=0, input_tokens=0, output_tokens=0, agent_type="", model="",
                           conversation=SimpleNamespace(messages=[{"role": "assistant", "content": f"wait… {EVIL}"}]),
                           timeline=[], result_text="", error_msg="")
    render_subagent_transcript(task)
    out = capsys.readouterr().out
    assert "wait" in out and _clean_of_injection(out)


def test_format_trace_detailed_thinking_is_sanitized():
    from axon.ui.render import format_trace
    trace = {"turn": 1, "steps": [{"kind": "llm", "data": {"iteration": 1, "model": "m", "thinking": f"hmm {EVIL}"}}]}
    assert _clean_of_injection(format_trace(trace, "detailed"))


def test_tool_card_thinking_and_options_are_sanitized():
    from axon.ui import tool_cards
    assert all(_clean_of_injection(r) for r in tool_cards.thinking_rows(f"think {EVIL}", 80))
    assert _clean_of_injection(" ".join(tool_cards.input_options("mcp__x__y", {"q": "a", f"k{EVIL}": f"v{EVIL}"})))
    for name, inp in (("Bash", {"command": f"ls {EVIL}", "description": f"List {EVIL}"}), ("Task", {"prompt": f"p {EVIL}", "description": f"d {EVIL}"}),
                      ("Write", {"path": f"a{EVIL}.py", "content": f"x {EVIL}"}), ("mcp__x__y", {f"k{EVIL}": f"v{EVIL}"})):
        for state in ("queued", "running", "done", "stopped"):
            for full in (False, True):
                call = tool_cards.CardCall(name, inp, content=f"out {EVIL}", state=state, notes=[f"hook blocked {EVIL}"])
                assert _clean_of_injection("\n".join(tool_cards.call_rows(call, 80, full=full))), (name, state, full)
    assert _clean_of_injection("\n".join(tool_cards.notice_rows(f"[Background command {EVIL}]\n{EVIL}", 80)))


def test_edit_diff_card_is_sanitized():
    from axon.ui.render import tool_result_rows
    rows = tool_result_rows("Edit", {"path": f"a{EVIL}.py", "old_string": "x = 1", "new_string": f"x = '{EVIL}'"},
                            "ok", width=80)
    assert _clean_of_injection("\n".join(rows))


def test_transcript_viewer_thinking_body_is_sanitized():
    from axon.ui.render import TranscriptEntry
    from axon.ui.transcript_view import TranscriptViewer
    e = TranscriptEntry("thinking", 1, title="Thought", summary="s", body=f"deep {EVIL}")
    v = TranscriptViewer([e], width=80, height=20)
    v.expand_all()
    assert _clean_of_injection("\n".join(r.text for r in v.rows()))


def test_switcher_sessions_are_sanitized(monkeypatch):
    from axon.session.store import DashboardSession
    from axon.ui import switcher
    raw = [DashboardSession(id="b", title=f"T{EVIL}", last_message=f"L{EVIL}", status="completed", updated_at=0.0,
                            is_current=False, path=None, total_tokens=0, message_count=0, tags=[f"g{EVIL}"],
                            is_starred=False, total_cost=0.0)]
    monkeypatch.setattr(switcher, "load_dashboard_sessions", lambda ws, active: raw)
    monkeypatch.setattr(switcher.plat, "is_interactive", lambda: True)
    seen = {}

    class FakeSelector:
        def __init__(self, items, **kw):
            seen["rows"] = [it.render(False, 100) for it in items]

        def run(self):
            return None

    monkeypatch.setattr(switcher, "Selector", FakeSelector)
    agent = SimpleNamespace(settings=SimpleNamespace(workspace="."), conversation=SimpleNamespace(messages=[]),
                            session=SimpleNamespace(active_session_id="a", active_file=None),
                            ledger=SimpleNamespace(total=lambda: 0.0))
    switcher.run_session_dashboard(agent)
    assert seen["rows"] and all(_clean_of_injection(r) for r in seen["rows"])


def test_pinned_footer_never_takes_the_whole_window(monkeypatch):
    from axon.ui import footer
    f = footer.PinnedFooter(SimpleNamespace(), lambda: "")
    f._active = True
    writes: list[str] = []
    monkeypatch.setattr(f, "_write", writes.append)
    monkeypatch.setattr(f, "build", lambda cols: [f"row {i}" for i in range(16)])
    monkeypatch.setattr(footer.plat, "term_size", lambda: (80, 14))
    f._paint_locked()
    assert f.height() <= 7
    assert "\x1b[1;7r" in "".join(writes)          # a scroll region of 14 - 7 rows, never <= 0


def test_long_math_block_fits_the_width():
    from axon.ui.markdown import format_markdown
    text = "$$\n" + " + ".join(f"x_{i}" for i in range(60)) + "\n$$"
    rows = format_markdown(text, max_width=40).splitlines()
    assert rows and all(display_width(r) <= 40 for r in rows)
