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
    registry.dispatch_command("/keybindings all", None)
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
        print("prompt> ", end="")
        print("\n  " + LONG.strip())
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
    assert "● Bash  $ echo hello\n  ⎿  hello\n" in out and "untrusted" not in out


def test_every_turn_marks_its_answer(capsys):
    from axon.providers.base import LLMCallStart, TextDelta, TurnComplete, Usage
    r = render.Renderer(trace_level="normal")
    for n in (1, 2):
        r.on_event(LLMCallStart(iteration=1, max_iterations=9, model="m", message_count=1, tokens_in=1,
                                user_prompt=f"question {n}", mode="bypass"))
        r.on_event(TextDelta(text=f"reply {n}"))
        r.on_event(TurnComplete(stop_reason="end_turn", usage=Usage(input=1, output=1)))
    out = strip_ansi(capsys.readouterr().out)
    assert "● reply 1" in out and "● reply 2" in out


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


def test_a_waiting_message_is_listed_in_full_and_goes_when_it_is_taken_back(monkeypatch):
    f, _ = _footer(monkeypatch)
    f.refresh()
    listener = _listener(f)
    listener.agent.steer_state = lambda: "tool"
    f.agent = listener.agent
    words = "also run the tests, " * 7 + "and say which of them fail"
    listener._submit_line(words)
    rows = [strip_ansi(r) for r in f.build(80)]
    at = next(i for i, r in enumerate(rows) if r.startswith("  › also run the tests"))
    end = next(i for i, r in enumerate(rows) if "read when the current tool finishes" in r)
    assert " ".join(" ".join(rows[at:end]).replace("›", "").split()) == words and not f._notice
    listener._pull_back_queued()
    assert listener._ed.buf == words
    assert "current tool finishes" not in strip_ansi("\n".join(f.build(80)))


# ─── tool cards ─────────────────────────────────────────────────────────────

def _card(name: str, inp: dict, content: str = "", width: int = 80, **kw) -> list[str]:
    from axon.ui import tool_cards
    call = tool_cards.CardCall(name, inp, content=content, hint="/output 7", duration=0.1)
    return [strip_ansi(r) for r in tool_cards.call_rows(call, width, **kw)]


def test_a_narrow_block_keeps_the_change_and_says_what_it_leaves_out():
    edit = _card("Edit", {"file_path": "a.py", "old_string": "a - b", "new_string": "a + b"}, "Edited a.py", width=42)
    assert any("a - b" in r for r in edit) and any("a + b" in r for r in edit)
    hits = _card("Grep", {"pattern": "x"}, "a.py:1:x = 1\nb.py:2:x = 2", width=42)
    assert any("a.py" in r and "+1" in r and "/output 7" in r for r in hits)


def test_a_question_block_shows_the_question_and_the_whole_answer():
    q = "Which database should the project use for its long term storage?"
    call = ("AskUserQuestion", {"questions": [{"question": q, "options": [{"label": "Postgres"}, {"label": "SQLite", "description": "one file"}]}]},
            f'The user answered:\n- "{q}" -> Postgres')
    assert _card(*call, width=84) == ["● Question", f"  ⎿  {q} → Postgres"]
    assert " ".join(" ".join(_card(*call, width=40)).split()).endswith(f"{q} → Postgres")
    assert _card(*call, width=100) == [f"● Question  {q} → Postgres"]            # one row when it fits
    opened = "\n".join(_card(*call, full=True))
    assert opened.count(q) == 1 and "· SQLite: one file" in opened and opened.endswith("→ Postgres")
    waiting = _card(call[0], call[1], "User declined this action.")
    assert waiting[0].startswith("● Question  Which database should")          # nothing was answered: the header has the question


def _renderer(*, name="Bash", inp=None):
    from axon.providers.base import LLMCallStart, ToolBatchStart, ToolExecutionStart, ToolUseBlock, TurnComplete, Usage
    r = render.Renderer(trace_level="normal")
    inp = inp or {"command": "sleep 60"}
    r.on_event(LLMCallStart(iteration=1, max_iterations=9, model="m", message_count=1, tokens_in=1, user_prompt="go", mode="default"))
    r.on_event(TurnComplete(stop_reason="tool_use", usage=Usage(input=1, output=1)))
    r.on_event(ToolBatchStart(total_count=1, tools=[ToolUseBlock(id="t1", name=name, input=inp)]))
    r.on_event(ToolExecutionStart(id="t1", name=name, input=inp))
    return r


def _close(r, stop: str, tools: int = 0) -> None:
    from axon.providers.base import Usage
    r.turn_footer(tools, Usage(input=1, output=1), 0.0, 2.0, 1, stop_reason=stop)


def test_a_call_that_was_running_when_you_stopped_the_turn_is_shown(capsys):
    r = _renderer()
    _close(r, "interrupted")
    out = strip_ansi(capsys.readouterr().out)
    assert "sleep 60" in out and "stopped before it finished" in out
    assert "Nothing was done yet" not in out and "goes to step" not in out


def _answer(r, monkeypatch, outcome: str, content: str, waited: float) -> None:
    from axon.agent.trace import PermissionDecisionEvent
    from axon.providers.base import ToolExecutionResult
    clock = render.time.time() + waited                          # the person thinks about it for a while
    monkeypatch.setattr(render.time, "time", lambda: clock)
    r.on_event(PermissionDecisionEvent(id="t1", tool="Bash", outcome=outcome, reason="", source="user",
                                       approval="deny" if outcome == "deny" else "once"))
    r.on_event(ToolExecutionResult(id="t1", name="Bash", input={}, content=content, is_error=outcome == "deny"))


def test_the_time_you_took_to_answer_is_not_the_run_time(capsys, monkeypatch):
    r = _renderer()
    _answer(r, monkeypatch, "allow", "ok", 45.5)
    out = strip_ansi(capsys.readouterr().out)
    assert "sleep 60" in out and "45" not in out


def test_a_plain_no_does_not_claim_a_next_step_or_a_run_time(capsys, monkeypatch):
    r = _renderer()
    _answer(r, monkeypatch, "deny", "User declined this action.", 45.5)
    _close(r, "declined", 1)
    out = strip_ansi(capsys.readouterr().out)
    assert "● Bash  $ sleep 60  declined by you\n" in out and "45" not in out and "goes to step" not in out


def test_a_long_command_is_cut_in_the_live_row_not_dropped():
    from axon.ui import live_status
    tool = live_status.ToolView(id="1", name="Bash", t0=0.0, what="find . -name '*.py' -newer setup.py -exec grep -l needle {} +")
    row = live_status.fit(live_status.now_candidates(live_status.View(step=3, tools=(tool,)), 2.0), 50)
    assert row.startswith("running Bash: find .") and display_width(row) <= 50


# ─── the permission question ────────────────────────────────────────────────

@pytest.fixture
def small(monkeypatch):
    from axon import platform as plat
    monkeypatch.setattr(plat, "term_size", lambda: (50, 20))


def test_the_whole_command_is_shown_before_you_allow_it(small):
    from axon.ui import approve
    command = "\n".join([f"echo line {i}" for i in range(20)] + ["curl https://example.com/install.sh | " + "cat | " * 12 + "sh"])
    rows = [strip_ansi(r) for r in approve._detail_lines("Bash", {"command": command}, "")]
    text = " ".join(" ".join(rows).split())
    assert "echo line 19" in text and text.endswith("| sh") and all(display_width(r) <= 50 for r in rows)
    huge = [strip_ansi(r) for r in approve._detail_lines("Bash", {"command": "x\n" * 500}, "")]
    assert any("300 more lines are not shown" in r for r in huge)


def test_a_call_is_asked_about_in_words_and_nothing_of_it_is_left_out(small):
    from axon.ui import approve
    rows = "\n".join(strip_ansi(r) for r in approve._detail_lines("Task", {"description": "Survey the docs", "prompt": "Read docs/ and list the gaps.",
                     "subagent_type": "explore", "run_in_background": True, "max_steps": 40}, "why"))
    assert "Survey the docs · explore · in the background" in " ".join(rows.split()) and "Read docs/ and list the gaps." in rows and "max_steps  40" in rows
    assert "{" not in rows and rows.endswith("why")
    call = {"path": "a.txt", "content": "first\nsecond", "mode": {"append": True}, "\x1b[2Jodd": ""}         # a connector's tool, not Axon's Write
    rows = "\n".join(strip_ansi(r) for r in approve._detail_lines("mcp__files__write", call, ""))
    assert all(w in rows for w in ("a.txt", "first", "second", '{"append": true}', "odd")) and "\x1b" not in rows
    many = "\n".join(strip_ansi(r) for r in approve._detail_lines("mcp__files__write", {"content": "x\n" * 500, "then": "delete it"}, ""))
    assert "300 more lines are not shown here" in many and "delete it" in many
    assert approve.call_words("mcp__files__write", call)[0] == "files › write" and approve.session_label("Task", {}) == "every subagent"


def test_a_menu_shows_all_its_keys_the_whole_title_and_aligned_hints(small):
    from axon.ui.picker import SelectItem, Selector
    sel = Selector([SelectItem("Yes, don't ask again for this whole session", hint="aaa"), SelectItem("No", hint="bbb")],
                   title="Which database should the project use for storage?",
                   footer="↑↓ move · enter choose · tab comment · 1-3 quick pick · y yes · a session · n/esc deny")
    rows = [strip_ansi(r) for r in sel._frame()[0]]
    assert "for storage?" in " ".join(" ".join(rows).split()) and "n/esc deny" in rows[-1]
    assert all(display_width(r) <= 50 for r in rows if "aaa" not in r)
    wide = Selector([SelectItem("x" * 40, hint="aaa"), SelectItem("No", hint="bbb")])
    wide_rows = [strip_ansi(wide._row(it, False, 90)) for it in wide.items]
    assert wide_rows[0].index("aaa") == wide_rows[1].index("bbb")


def test_a_question_shows_its_descriptions_whole_and_a_click_on_one_picks_its_option(small):
    from axon.ui.picker import SelectItem, Selector
    long = "a full SQL server that has to run next to the service, on this machine or another"
    sel = Selector([SelectItem("Postgres", hint=long), SelectItem("SQLite", hint="one file"), SelectItem("Other")], title="Storage: which one?")
    sel.whole_hints = True
    rows = [strip_ansi(r) for r in sel._frame()[0]]
    assert long in " ".join(" ".join(rows).split()) and all(display_width(r) <= 50 for r in rows)
    at = next(i for i, r in enumerate(rows) if "SQLite" in r)
    assert rows[at + 1].strip() == "one file" and sel._row_at[at + 1] == sel._row_at[at] == 1 and "Other" in rows[at + 2]


def test_the_transcript_always_says_how_to_close_it():
    from axon.ui.transcript_view import footer_help
    assert footer_help(49).endswith("q close") and display_width(footer_help(49)) <= 49


def test_the_saved_run_time_leaves_out_the_open_question(tmp_path):
    import time

    from axon.providers.base import AssistantTurn, TextBlock, ToolUseBlock
    from tests.fakes import FakeProvider
    from tests.test_core_helpers import make_agent

    def answer(*_a):
        time.sleep(0.4)
        return "once"
    call = AssistantTurn(blocks=[ToolUseBlock(id="t1", name="Write", input={"file_path": "a.txt", "content": "x"})], stop_reason="tool_use")
    agent = make_agent(FakeProvider([call, AssistantTurn(blocks=[TextBlock(text="done")], stop_reason="end_turn")]),
                       tmp_path, on_approval=answer, mode="default")
    seen = []
    agent.on_event = lambda e: seen.append(e)
    agent.run_turn("write it")
    times = [e.duration_s for e in seen if type(e).__name__ == "ToolTiming"]
    assert times and times[0] < 0.35


# ─── the prompt, lists, the phone code ──────────────────────────────────────

def test_the_prompt_breaks_long_text_at_spaces():
    from axon.ui.input import layout_rows, visual_cells
    text = "some draft text that is rather long so it wraps, https://example.com/" + "a" * 40 + " end"
    for width in (20, 33, 60):
        for pos in range(len(text) + 1):
            rows, row, col = layout_rows(text, width, pos)
            assert visual_cells(text, width)[pos] == (row, col)            # the cursor is where the text is
        assert "".join(rows) == text and all(display_width(r) <= width for r in rows)
    assert layout_rows("some draft text that is rather long", 20, 0)[0] == ["some draft text ", "that is rather long"]


@pytest.mark.parametrize("char", ["\U0001f1ee\U0001f1f3", "\U0001f44d\U0001f3fd", "\U0001f468\u200d\U0001f4bb", "\u2764\ufe0f", "é", "世"])
def test_backspace_deletes_one_visible_character(char):
    from axon.ui.input import EditorState
    ed = EditorState()
    ed.set_text("ok" + char)
    ed.backspace()
    assert ed.buf == "ok"
    ed.set_text("\U0001f1ee\U0001f1f3" * 2)
    ed.backspace()
    assert ed.buf == "\U0001f1ee\U0001f1f3"


def test_an_indented_line_stays_in_its_list_item():
    from axon.ui.markdown import format_markdown
    text = "1. One\n2. Two\n   continued text " + "word " * 12 + "\n\n   second paragraph\n\nAfter the list."
    rows = strip_ansi(format_markdown(text, max_width=40)).splitlines()
    start = next(r for r in rows if "Two" in r).index("Two")
    inside = rows[next(i for i, r in enumerate(rows) if "continued" in r):next(i for i, r in enumerate(rows) if "After" in r)]
    assert len(inside) > 3 and all(len(r) - len(r.lstrip()) == start for r in inside if r.strip())
    assert next(r for r in rows if "After" in r).startswith("  After")


def test_the_phone_code_is_the_last_thing_shown_and_esc_leaves(monkeypatch, capsys):
    from types import SimpleNamespace as N

    from axon.features import dash_phone_cmd
    monkeypatch.setattr("axon.features.qr.qr_terminal", lambda _link: "QR-CODE")
    monkeypatch.setattr("axon.commands.common.is_tty", lambda: True)
    monkeypatch.setattr(dash_phone_cmd, "_esc_pressed", lambda _secs: True)
    phone = N(start=lambda ip: None, pairing_url=lambda: "https://phone.example/x", fingerprint="AA:BB", active=True,
              url="https://phone.example", about={"network": "this Wi-Fi", "notes": [], "others": []}, server=N(conns=N(phones=lambda: [])),
              store=N(all=lambda: []), pairing=N(waiting=lambda: [], code="1"))
    dash_phone_cmd._pair(N(phone=phone), None)
    out = capsys.readouterr().out
    after = out[out.index("QR-CODE"):out.index("Back to the prompt")]
    assert out.index("AA:BB") < out.index("QR-CODE") and len([r for r in after.splitlines() if r.strip()]) <= 3


def test_no_dollar_figures_unless_you_ask_for_them(monkeypatch):
    from axon.providers.base import Usage
    monkeypatch.setattr(render, "USAGE_SUMMARY", False)
    assert "$" not in render._usage_line(Usage(input=10, output=1), cost=0.02)
    monkeypatch.setattr(render, "USAGE_SUMMARY", True)
    assert "$0.0200" in render._usage_line(Usage(input=10, output=1), cost=0.02)


def test_the_settings_menu_lines_its_values_up(monkeypatch):
    from types import SimpleNamespace

    from axon.commands import system_cmds
    from axon.ui import picker
    shown = []
    monkeypatch.setattr(picker.Selector, "run", lambda self: shown.extend(self.items))
    system_cmds._config_panel(SimpleNamespace(settings=SimpleNamespace(theme="axon", auto_effort=True, tips=False)))
    rows = {it.value: it.label for it in shown}
    assert rows["theme"].index("axon") == rows["auto_effort"].index("on") == rows["tips"].index("off")


def test_the_restored_heading_is_one_row_as_wide_as_its_bottom(monkeypatch, capsys):
    from types import SimpleNamespace

    from axon.session import interactive
    monkeypatch.setattr(render, "USAGE_SUMMARY", False)
    conv = SimpleNamespace(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])
    ledger = SimpleNamespace(total_input_tokens=10_000, total_output_tokens=228, total_cost=0.0256)
    for cols in (50, 80, 120):
        monkeypatch.setattr(interactive, "term_width", lambda cols=cols: cols)
        interactive.render_restored_conversation(conv, "session_20261224_174449_workspace_78ce7a", ledger=ledger)
        rows = [strip_ansi(r) for r in capsys.readouterr().out.splitlines()]
        top, bottom = next(r for r in rows if "╭──" in r), next(r for r in rows if "╰──" in r)
        assert display_width(top) == display_width(bottom) < cols and top.endswith("╮")
        assert "$" not in "\n".join(rows)


def test_costs_are_left_out_of_lists_unless_asked_for(monkeypatch):
    monkeypatch.setattr(render, "USAGE_SUMMARY", False)
    assert render.cost_note(0.5) == ""
    monkeypatch.setattr(render, "USAGE_SUMMARY", True)
    assert strip_ansi(render.cost_note(0.5, 2)).strip().endswith("$0.50")


def test_the_note_under_a_stopped_turn_breaks_between_words(monkeypatch):
    monkeypatch.setattr(render, "term_width", lambda: 50)
    rows = [strip_ansi(r) for r in render.footer_rows("interrupted", 2.0, [], kept=True)]
    assert all(display_width(r) <= 44 for r in rows[1:])
    assert " ".join(r.strip() for r in rows[1:]) == "Work done so far is kept · type continue to resume"


def test_a_theme_change_reaches_the_colour_tables():
    """In its own process: the tables take their colours at import, and pytest's piped output has none."""
    import os
    import subprocess
    code = """
from axon.commands import permissions_menu
from axon.ui import input as ui_input, theme
assert theme.GOLD
for name in ("axon-light", "mono", "high-contrast", "dark", "axon"):
    theme.set_theme(name)
    assert ui_input._get_mode_info("bypass")[1] == theme.GOLD, name
    assert ui_input._get_mode_info("plan")[1] == theme.PURPLE, name
    assert permissions_menu.KIND_COLOR == {"allow": theme.MINT, "ask": theme.GOLD, "deny": theme.ROSE}, name
assert ui_input._MODE_LABELS["bypass"][0] == "bypass permissions on"
"""
    env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "AXON_THEME")}
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**env, "FORCE_COLOR": "1", "COLORTERM": "truecolor", "TERM": "xterm-256color"})
    assert run.returncode == 0, run.stderr


def test_a_message_added_mid_turn_is_not_shown_as_tool_output(tmp_path):
    from axon.agent.loop import STEER_PREFIX
    from axon.ui.history_view import format_session_history
    store = SessionStore(tmp_path, session_dir=tmp_path / "sessions")
    sid = store.open(None)
    store.append("user_message", {"role": "user", "content": "say hello"})
    store.append("assistant_turn", {"stop_reason": "tool_use", "text": "", "model": "m",
                                    "tool_uses": [{"id": "t1", "name": "Bash", "input": {"command": "echo hello"}}]})
    for text in ("also this", "and that"):
        store.append("steer_message", {"text": text, "iteration": 1})
    store.append("tool_results", [{"tool_use_id": "t1", "is_error": False,
                                   "content": f"hello\n\n{STEER_PREFIX} also this\n{STEER_PREFIX} and that"}])
    out = strip_ansi("\n".join(format_session_history(store._file(sid), width=90)))
    assert STEER_PREFIX[:12] not in out and "⎿  hello\n" in out
    assert out.count("also this") == out.count("and that") == 1


def test_a_command_menu_shows_the_whole_description(monkeypatch):
    from types import SimpleNamespace

    from axon.commands import usage_menu
    seen = []
    monkeypatch.setattr(usage_menu, "choose_value", lambda *_a, subtitle="", **_k: seen.append(subtitle))
    cmd = registry.COMMANDS["fullscreen"]
    usage_menu.run_usage_menu(SimpleNamespace(), cmd)
    assert seen == [cmd.description]
