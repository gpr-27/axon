"""What a person sees in the terminal: rows that fit the window, nothing hidden, nothing shown twice."""
from __future__ import annotations

import io
import sys

import pytest

from axon.commands import common, registry
from axon.session.store import SessionStore
from axon.ui import render, theme
from axon.ui.theme import display_width, fold_row, strip_ansi


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def _window(monkeypatch, cols: int = 60) -> _Tty:
    """A terminal of *cols* columns; what is printed ends up in the returned stream."""
    out = _Tty()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _Tty())
    for module in (common, theme):
        monkeypatch.setattr(module, "term_width", lambda: cols)
    return out


# ─── rows wider than the window ─────────────────────────────────────────────

LONG = "word " * 20


@pytest.mark.parametrize("row,lead", [
    ("  " + LONG, "  "),
    ("  │ " + LONG, "  │ "),
    ("  - " + LONG, "    "),
    ("  Workspace   " + LONG, " " * 14),
    ("  │ Fix         " + LONG, "  │ " + " " * 12),
])
def test_a_long_row_folds_at_spaces_and_lines_up_under_its_text(row, lead):
    rows = fold_row(row.rstrip(), 40).split("\n")
    assert len(rows) > 1 and all(display_width(r) <= 40 for r in rows)
    assert all(r.startswith(lead + "word") for r in rows[1:])
    assert " ".join(" ".join(rows).replace("│", "").split()) == " ".join(row.replace("│", "").split())


def test_a_folded_row_keeps_its_colour_on_every_line():
    rows = fold_row(f"  \033[36m{LONG}\033[0m".rstrip(), 40).split("\n")
    assert len(rows) > 2 and all("\033[36m" in r and r.rstrip().endswith("\033[0m") for r in rows)


def test_a_long_link_stays_in_one_piece():
    url = "https://example.com/" + "a" * 60
    assert fold_row(f"  Open this page on your phone: {url} and allow it", 40).split("\n") == [
        "  Open this page on your phone:", f"  {url}", "  and allow it"]


@pytest.mark.parametrize("row", ["  short", "\033[2K\r" + LONG])
def test_short_rows_and_cursor_moves_are_left_alone(row):
    assert fold_row(row, 40) == row


def test_a_rule_and_the_edge_of_a_box_get_shorter_instead_of_folding():
    for row in ("  " + "─" * 60, "\033[36m╭─ Title " + "─" * 60 + "\033[0m"):
        cut = fold_row(row, 40)
        assert "\n" not in cut and display_width(cut) == 39 and strip_ansi(cut)[:8] == strip_ansi(row)[:8]


def test_the_doctor_box_fits_the_window(monkeypatch):
    monkeypatch.setattr(render, "layout_width", lambda: 48)
    rows = strip_ansi(render.render_doctor_box("Subagents: " + ", ".join(["analytics"] * 9) + "\nHome: /" + "x" * 90)).splitlines()
    assert all(display_width(r) <= 50 for r in rows)
    assert rows[2].startswith("  │ " + " " * 19 + "analytics")        # under the value, not under the label


def test_the_shortcut_list_lines_up(monkeypatch):
    window = _window(monkeypatch, 200)
    registry.dispatch_command("/keybindings", None)
    rows = [r for r in strip_ansi(window.getvalue()).splitlines() if r.startswith("    ") and ":" in r]
    from axon.ui.keybindings import describe_action, effective_keybindings
    starts = {r.index(describe_action(r.split()[-1])) for r in rows if r.split()[-1] in effective_keybindings()}
    assert len(rows) > 20 and len(starts) == 1


def test_a_command_never_prints_over_the_edge_of_the_window(monkeypatch):
    window = _window(monkeypatch)
    def handler(_agent, _arg):
        print("  " + LONG)
        print("  one", end=" ")
        print("two")
    registry._run_handler(handler, None, "", "/x")
    rows = window.getvalue().splitlines()
    assert len(rows) > 2 and all(display_width(r) <= 60 for r in rows)
    assert rows[-1] == "  one two"
    assert sys.stdout is window                 # the real stream is back


def test_command_output_that_is_piped_is_not_folded(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    with common.folded_output():
        print("  " + LONG)
    assert out.getvalue() == "  " + LONG + "\n"


def test_the_trust_question_breaks_at_spaces(monkeypatch, tmp_path):
    from axon.hooks import trust
    window = _window(monkeypatch, 50)
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    ws = tmp_path / "work"
    ws.mkdir()
    trust.prompt_if_needed(ws, ask=lambda _q: "n", full_access=True)
    text = window.getvalue()
    assert "edits files" in " ".join(text.split())
    assert f"\n  {ws.resolve()}\n" in text                 # the folder is not cut in the middle
    assert all(display_width(r) <= 50 for r in text.splitlines() if str(ws.resolve()) not in r)


# ─── a chat drawn again from its file ───────────────────────────────────────

def test_a_restored_card_shows_the_output_without_the_marks_for_the_model(tmp_path):
    from axon import untrusted
    from axon.ui.history_view import format_session_history
    marked = untrusted._OPEN + 'command output" id="0123456789abcdef">\nhello\n</untrusted id="0123456789abcdef">'
    assert untrusted.unwrap(marked) == "hello"
    store = SessionStore(tmp_path, session_dir=tmp_path / "sessions")
    sid = store.open(None)
    store.append("user_message", {"role": "user", "content": "say hello"})
    store.append("assistant_turn", {"stop_reason": "tool_use", "text": "", "model": "m",
                                    "tool_uses": [{"id": "t1", "name": "Bash", "input": {"command": "echo hello"}}]})
    store.append("tool_results", [{"tool_use_id": "t1", "content": marked, "is_error": False}])
    out = strip_ansi("\n".join(format_session_history(store._file(sid), width=90)))
    assert "untrusted" not in out and "hello" in out
    assert "(5 B" in out                        # the size the live view gave


def test_every_turn_labels_its_answer(capsys):
    from axon.providers.base import LLMCallStart, TextDelta, TurnComplete, Usage
    r = render.Renderer(trace_level="normal")
    for n in (1, 2):
        r.on_event(LLMCallStart(iteration=1, max_iterations=9, model="m", message_count=1, tokens_in=1,
                                user_prompt=f"question {n}", mode="bypass"))
        r.on_event(TextDelta(text=f"reply {n}"))
        r.on_event(TurnComplete(stop_reason="end_turn", usage=Usage(input=1, output=1)))
    out = strip_ansi(capsys.readouterr().out)
    assert "reply 2" in out and out.count("ANSWER") == 2


def test_storage_knows_the_files_axon_creates():
    from axon import storage
    for name in ("memory.db", "memory.db-shm", "memory.db-wal", "memory.lock", "files"):
        assert storage._classify(name, storage.HOME_ENTRIES, None)[0] == "known"


# ─── the pinned rows while a turn runs ──────────────────────────────────────

def _footer(monkeypatch, size=(80, 24)):
    from types import SimpleNamespace

    from axon.ui import footer as footer_mod
    now = {"size": size}
    monkeypatch.setattr(footer_mod.plat, "term_size", lambda: now["size"])
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    f = footer_mod.PinnedFooter(SimpleNamespace(), lambda: "")
    f._out, f._active = io.StringIO(), True
    return f, now


def test_a_note_in_the_footer_is_shown_once(monkeypatch):
    f, _ = _footer(monkeypatch)
    f.notice("copied")
    assert strip_ansi("\n".join(f.build(80))).count("copied") == 1
    f.notice("a very long note " * 10)
    assert all(display_width(r) <= 80 for r in f.build(80))


@pytest.mark.parametrize("size", [(120, 40), (50, 20)])
def test_a_new_window_size_never_erases_rows_of_the_answer(monkeypatch, size):
    f, now = _footer(monkeypatch)
    f.refresh()
    f._out.truncate(0), f._out.seek(0)
    now["size"] = size
    f.refresh()
    before_rows = f._out.getvalue().split("\n", 1)[0]          # what is written before the new rows are made
    assert "\033[2K" not in before_rows                        # no erase at the old positions
    assert "\033[J" in before_rows                             # everything under the cursor was the footer


def _listener(footer):
    from types import SimpleNamespace

    from axon.agent.state import MessageQueue
    from axon.ui.in_flight import InFlightInputListener
    agent = SimpleNamespace(cancel_current_turn=lambda: None, message_queue=MessageQueue())
    listener = InFlightInputListener(agent)
    listener._footer = footer
    return listener


def test_interrupting_is_said_in_the_footer_not_in_the_answer(monkeypatch, capsys):
    f, _ = _footer(monkeypatch)
    f.refresh()
    _listener(f).handle_key("esc")
    assert "Interrupting" in strip_ansi("\n".join(f.build(80)))
    assert "Interrupting" not in capsys.readouterr().out


def test_the_queue_note_says_queued_once_and_goes_when_the_message_is_taken_back(monkeypatch):
    f, _ = _footer(monkeypatch)
    f.refresh()
    listener = _listener(f)
    listener.agent.steer_state = lambda: "tool"
    f.agent = listener.agent
    listener._submit_line("also run the tests")
    assert f._notice.count("queued") == 1 and "#1" in f._notice
    listener._pull_back_queued()
    assert listener._ed.buf == "also run the tests"
    assert "#1" not in strip_ansi("\n".join(f.build(80)))
