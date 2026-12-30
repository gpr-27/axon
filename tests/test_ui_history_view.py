"""The full-history view is drawn from the transcript file, so earlier turns never lose their thinking,
tool calls or outputs, even after the model's context was compacted or old outputs were evicted."""
from __future__ import annotations

from pathlib import Path

from axon.session.store import SessionStore
from axon.ui.history_view import format_session_history
from axon.ui.theme import strip_ansi


def _session(tmp_path: Path) -> Path:
    store = SessionStore(tmp_path, session_dir=tmp_path / "sessions")
    sid = store.open(None)
    store.append("user_message", {"role": "user", "content": "find the handler"})
    store.append("assistant_turn", {"stop_reason": "tool_use", "text": "Let me search.", "thinking": "The handler is probably in app.py.",
                                    "tool_uses": [{"id": "t1", "name": "Grep", "input": {"pattern": "def handle"}}],
                                    "model": "deepseek-v4-flash", "cost": 0.01, "duration_s": 1.5,
                                    "usage": {"input": 9000, "output": 40}})
    store.append("tool_results", [{"tool_use_id": "t1", "content": "src/app.py:12:def handle(x):", "is_error": False,
                                   "duration_s": 0.02}])
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "It is in **app.py**.", "thinking": "",
                                    "tool_uses": [], "model": "deepseek-v4-flash", "cost": 0.005, "duration_s": 0.8,
                                    "usage": {"input": 9100, "output": 12}})
    # the model's context is compacted: the earlier turn survives only as a summary for the model
    store.append("compaction", {"messages": [{"role": "user", "content": "Summary of earlier conversation"}]})
    store.append("user_message", {"role": "user", "content": "now run the tests"})
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "All 5 tests pass.", "thinking": "",
                                    "tool_uses": [], "model": "deepseek-v4-flash", "cost": 0.004, "duration_s": 0.5,
                                    "usage": {"input": 300, "output": 8}})
    return Path(store._file(sid))


def test_earlier_turns_keep_thinking_tool_calls_and_outputs_after_compaction(tmp_path: Path) -> None:
    out = strip_ansi("\n".join(format_session_history(_session(tmp_path), width=90)))
    assert "› find the handler" in out and "› now run the tests" in out
    assert "The handler is probably in app.py." in out          # thinking of an old turn
    assert '● Grep  "def handle"' in out and "src/app.py" in out and "def handle(x)" in out   # its tool call and output
    assert "● It is in app.py." in out and "● All 5 tests pass." in out
    assert "context compacted" in out                            # the compaction is shown, nothing hidden
    assert "replied in" not in out                               # usage is shown once, at the end of the turn
    table = [" ".join(r.strip("│ ").split()) for r in out.splitlines()]
    assert "usage by step" in table
    assert "1 deepseek-v4-flash 1.5s 9.0k - - 40 $0.0100" in table


def test_row_tags_follow_tool_blocks(tmp_path: Path) -> None:
    tags: list = []
    rows = format_session_history(_session(tmp_path), width=90, row_tags=tags, tool_tags={"t1": 42})
    assert len(tags) == len(rows)
    grep_rows = [i for i, r in enumerate(rows) if "● Grep  " in strip_ansi(r)]
    assert grep_rows and tags[grep_rows[0]] == 42


def test_restored_step_shows_what_the_live_step_showed(tmp_path: Path) -> None:
    """The context line, the provider, the tool results fed back and the thinking time are saved with each call
    and drawn in the restored view exactly as the live view drew them."""
    store = SessionStore(tmp_path, session_dir=tmp_path / "sessions")
    sid = store.open(None)
    store.append("user_message", {"role": "user", "content": "make hi files"})
    store.append("assistant_turn", {"stop_reason": "tool_use", "text": "", "thinking": "Plan the files.",
                                    "tool_uses": [{"id": "w1", "name": "Write", "input": {"path": "hi1.txt"}}],
                                    "model": "deepseek-v4-flash", "cost": 0.01, "duration_s": 1.0,
                                    "usage": {"input": 100, "output": 9},
                                    "call": {"message_count": 2, "tokens_in": 900, "provider": "AgentRouter",
                                             "fed_back": []},
                                    "thinking_s": [0.2]})
    store.append("tool_results", [{"tool_use_id": "w1", "content": "Created hi1.txt", "is_error": False}])
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "Done.", "thinking": "Check it.",
                                    "tool_uses": [], "model": "deepseek-v4-flash", "cost": 0.005, "duration_s": 0.8,
                                    "usage": {"input": 300, "output": 8},
                                    "call": {"message_count": 16, "tokens_in": 14100, "provider": "AgentRouter",
                                             "fed_back": [{"id": "w1", "name": "Write", "target": "hi1.txt",
                                                           "lines": 1, "bytes": 10900, "tokens": 2900,
                                                           "is_error": False}]},
                                    "thinking_s": [0.0]})
    out = strip_ansi("\n".join(format_session_history(Path(store._file(sid)), width=110, trace_level="detailed")))
    assert "LLM call · deepseek-v4-flash (AgentRouter) · reads 2 messages (~900 tokens)" in out
    assert "reads 16 messages (~14.1k tokens)" in out
    assert "includes 1 tool result from step 1 (10.6 KB · ~2.9k tokens)" in out
    assert "✓ Write hi1.txt · 1 lines · 10,900 bytes · ~2.9k tok" in out   # the tool call fed into the step
    assert "thought for 0.2s" in out and "thought for 0.0s" in out


def test_what_checked_the_changes_stands_under_the_footer(tmp_path: Path) -> None:
    path = _session(tmp_path)
    store = SessionStore(tmp_path, session_dir=tmp_path / "sessions")
    store.open(path.parent.name)
    store.append("verification", {"state": "unchecked", "text": "Changed 1 file, not checked: no check ran."})
    store.append("turn_end", {"stop_reason": "end_turn", "duration_s": 1.5})
    store.append("user_message", {"role": "user", "content": "thanks"})
    rows = [strip_ansi(r) for r in format_session_history(path, width=90)]
    at = rows.index("  Changed 1 file, not checked: no check ran.")
    assert "✓ Done" in rows[at - 2] and rows[at - 1] == rows[at + 1] == ""
    assert sum("not checked" in r for r in rows) == 1
