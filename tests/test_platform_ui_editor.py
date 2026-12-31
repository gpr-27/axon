"""
Tests for the prompt editor, shared selector, in-flight listener, approval prompt and pickers.
Keyboard input is scripted through axon.platform.read_key, so these exercise exactly the code
paths used on Windows consoles as well as POSIX terminals.
"""
from __future__ import annotations

import contextlib
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon import platform as plat
from axon.ui import input as ui_input
from axon.ui.input import EditorState, layout_rows, read_input
from axon.ui.picker import SelectItem, Selector, pick
from axon.ui.theme import strip_ansi


@pytest.fixture
def keys(monkeypatch):
    """Script keyboard input: keys(["a", "enter"])."""
    def install(seq: list[str]) -> None:
        q = deque(seq)

        def fake_read_key(timeout=None, report_resize=True):
            if not q:
                raise AssertionError("ran out of scripted keys")
            return q.popleft()
        monkeypatch.setattr(plat, "read_key", fake_read_key)
        monkeypatch.setattr(plat, "is_interactive", lambda: True)
        monkeypatch.setattr(plat, "raw_terminal", lambda *a, **k: contextlib.nullcontext(True))
        monkeypatch.setattr(plat, "setup_console", lambda: None)
        monkeypatch.setattr(plat, "term_size", lambda: (80, 24))
    return install


@pytest.fixture(autouse=True)
def _isolate_history(monkeypatch):
    monkeypatch.setattr(ui_input, "_SESSION_HISTORY", [])
    monkeypatch.setattr(ui_input, "_VIM_ENABLED", False)          # an earlier test may have turned it on
    monkeypatch.setattr(ui_input, "registered_slash_commands", lambda cwd=None: [])
    ui_input.set_prompt_agent(None)     # an agent left by an earlier test would bring its own project, with its own history


# ── read_input end to end ──────────────────────────────────────────────────

def test_type_and_submit(keys) -> None:
    keys(list("hello") + ["enter"])
    assert read_input() == ("hello", None, 0)


def test_multiline_shift_enter_backslash_and_paste(keys) -> None:
    keys(["a", "shift-enter", "b", "\\", "enter", "c", plat.PASTE_PREFIX + "\nd", "enter"])
    assert read_input()[0] == "a\nb\nc\nd"


def test_shift_tab_cycles_mode(keys) -> None:
    keys(["shift-tab", "shift-tab", "x", "enter"])
    assert read_input(mode="default") == ("x", "plan", 0)


def test_ctrl_c_clears_then_twice_exits(keys) -> None:
    keys(list("draft") + ["ctrl-c", "ctrl-c", "ctrl-c"])
    with pytest.raises(EOFError):
        read_input()


def test_up_restores_cleared_draft(keys) -> None:
    keys(list("draft") + ["ctrl-c", "up", "enter"])
    assert read_input()[0] == "draft"


def test_ctrl_d_twice_exits(keys) -> None:
    keys(["ctrl-d", "ctrl-d"])
    with pytest.raises(EOFError):
        read_input()


def test_esc_esc_on_empty_prompt_requests_rewind(keys) -> None:
    keys(["esc", "esc"])
    assert read_input()[0] == ui_input.REWIND


def test_left_on_empty_opens_switcher_ctrl_o_opens_transcript_alt_l_cycles_trace(keys) -> None:
    keys(["left"])
    assert read_input()[0] == ui_input.SWITCH_SESSION
    keys(["ctrl-o"])
    assert read_input()[0] == "/transcript"
    keys(["alt-l"])
    assert read_input()[0] == ui_input.TRACE_CYCLE


def test_slash_menu_enter_runs_selected_command(keys) -> None:
    keys(list("/cos") + ["enter"])
    assert read_input()[0] == "/cost"


def test_slash_menu_tab_fills_and_keeps_editing(keys) -> None:
    keys(list("/mod") + ["tab"] + list("gpt") + ["enter"])
    assert read_input()[0] == "/model gpt"


def test_file_completion(keys, tmp_path, monkeypatch) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main_module.py").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ui_input, "match_files", lambda q, cwd=None, limit=50: ["src/main_module.py"])
    keys(list("see @mai") + ["tab"] + list("now") + ["enter"])
    assert read_input()[0] == "see @src/main_module.py now"


def test_history_is_persisted_and_recalled(keys) -> None:
    keys(list("first prompt") + ["enter"])
    read_input()
    ui_input._SESSION_HISTORY.clear()
    assert "first prompt" in ui_input.load_history()
    keys(["up", "enter"])
    assert read_input()[0] == "first prompt"


def test_ctrl_r_reverse_search(keys) -> None:
    for text in ("deploy staging", "run tests", "deploy prod"):
        ui_input.add_history(text)
    keys(["ctrl-r"] + list("dep") + ["ctrl-r", "enter"])
    assert read_input()[0] == "deploy staging"


def test_large_paste_collapses_to_chip_but_submits_full_text(keys) -> None:
    big = "\n".join(f"line {i}" for i in range(40))
    keys([plat.PASTE_PREFIX + big, "enter"])
    assert read_input()[0] == big


def test_question_mark_on_empty_shows_shortcuts(keys) -> None:
    keys(["?"])
    assert read_input()[0] == "/kb"


def test_plain_fallback_when_not_a_tty(monkeypatch) -> None:
    monkeypatch.setattr(plat, "is_interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "  piped text  ")
    assert read_input() == ("piped text", None, 0)


# ── editor state units ─────────────────────────────────────────────────────

def test_layout_rows_wraps_wide_chars() -> None:
    rows, r, c = layout_rows("世界世界世", 6, 5)
    assert rows == ["世界世", "界世"]
    assert (r, c) == (1, 4)


def test_kill_and_yank_ring() -> None:
    st = EditorState(buf="one two three", pos=13)
    st.kill(st.word_left(), st.pos)
    assert st.buf == "one two "
    st.yank()
    assert st.buf == "one two three"


def test_vertical_movement_in_multiline_buffer() -> None:
    st = EditorState(buf="abc\ndefgh", pos=8)
    assert st.move_vertical(-1) and st.pos == 3
    assert not st.move_vertical(-1)


def test_history_prefix_filter() -> None:
    st = EditorState(history=["git status", "ls", "git push"], buf="git", pos=3)
    assert st.history_step(-1) and st.buf == "git push"
    assert st.history_step(-1) and st.buf == "git status"
    assert st.history_step(1) and st.buf == "git push"


# ── selector / pickers ─────────────────────────────────────────────────────

def test_selector_navigation_and_filter(keys) -> None:
    items = [SelectItem(n, value=n) for n in ("alpha", "beta", "gamma")]
    keys(["down", "enter"])
    assert Selector(items).run().value == "beta"
    keys(list("gam") + ["enter"])
    assert Selector(items, filterable=True).run().value == "gamma"
    keys(["esc"])
    assert Selector(items).run() is None


def test_selector_tabs(keys) -> None:
    data = {0: ["a1", "a2"], 1: ["b1"]}
    keys(["tab", "enter"])
    sel = Selector(tabs=["A", "B"], items_for_tab=lambda i: [SelectItem(x, value=x) for x in data[i]])
    assert sel.run().value == "b1"


def test_pick_interactive_and_digit_shortcut(keys) -> None:
    keys(["2"])
    assert pick(["x", "y", "z"]) == "y"


def test_pick_lines_up_names_and_hints_beside_the_current_one(monkeypatch) -> None:
    from axon.ui import picker
    seen: list[str] = []
    monkeypatch.setattr(picker.plat, "is_interactive", lambda: True)
    monkeypatch.setattr(picker.Selector, "run", lambda self: seen.extend(strip_ansi(row) for row in self._frame()[0]))
    pick(["reflex", "quantum"], current="quantum", hints={"reflex": "fast", "quantum": "deep"})
    reflex, quantum = [row for row in seen if "fast" in row or "deep" in row]
    assert reflex.index("reflex") == quantum.index("quantum") and reflex.index("fast") == quantum.index("deep")


def test_switcher_on_key_new_chat_with_prompt(keys, monkeypatch) -> None:
    import axon.ui.switcher as sw
    session = SimpleNamespace(active_session_id="s1", active_file=Path("s1.jsonl"))
    agent = SimpleNamespace(settings=SimpleNamespace(workspace=Path(".")), session=session,
                            conversation=SimpleNamespace(messages=[]), ledger=SimpleNamespace(total=lambda: 0.0))
    monkeypatch.setattr(sw, "load_dashboard_sessions", lambda ws, active: [])
    keys(["n"] + list("fix bug") + ["enter"])
    assert sw.run_session_dashboard(agent) == "__NEW_SESSION__:fix bug"


# ── approvals and in-flight listener ───────────────────────────────────────

def test_approval_denied_without_tty(monkeypatch) -> None:
    from axon.ui.approve import ask_approval
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert ask_approval("Bash", {"command": "rm -rf build"}) == "deny"


def test_approval_menu(keys, monkeypatch) -> None:
    from axon.ui.approve import ask_approval
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    keys(["down", "enter"])
    assert ask_approval("Bash", {"command": "ls", "description": "list"}) == "always"


def test_in_flight_keys_queue_prompt() -> None:
    from axon.agent.state import MessageQueue
    from axon.ui.in_flight import InFlightInputListener
    agent = SimpleNamespace(message_queue=MessageQueue())
    listener = InFlightInputListener(agent)
    for k in list("next tsk") + ["left", "a", "backspace", "end", "enter"]:
        listener.handle_key(k)
    assert [it.text for it in agent.message_queue.items] == ["next tsk"]


def test_in_flight_esc_interrupts_turn() -> None:
    from axon.ui.in_flight import InFlightInputListener
    called = []
    agent = SimpleNamespace(cancel_current_turn=lambda: called.append(True))
    listener = InFlightInputListener(agent)
    listener.handle_key("x")
    listener.handle_key("esc")       # clears the draft only
    assert called == []
    listener.handle_key("esc")       # empty draft: interrupt
    assert called == [True]


def test_paused_stops_and_resumes_listener(monkeypatch) -> None:
    import threading
    from axon.ui import in_flight
    states = []

    @contextlib.contextmanager
    def fake_raw(*a, **k):
        states.append("raw")
        try:
            yield True
        finally:
            states.append("cooked")
    monkeypatch.setattr(plat, "is_interactive", lambda: True)
    monkeypatch.setattr(plat, "raw_terminal", fake_raw)
    monkeypatch.setattr(plat, "read_key", lambda timeout=None, report_resize=True: (threading.Event().wait(0.01), None)[1])
    listener = in_flight.InFlightInputListener(SimpleNamespace())
    with listener:
        for _ in range(100):
            if states:
                break
            threading.Event().wait(0.01)
        with in_flight.paused():
            assert states[-1] == "cooked"
            assert listener.is_paused
        for _ in range(100):
            if states.count("raw") >= 2:
                break
            threading.Event().wait(0.01)
        assert states.count("raw") >= 2
    assert not listener._thread


def test_the_list_under_the_prompt_has_main_and_what_runs():
    import time
    from types import SimpleNamespace as N
    from axon.ui.theme import strip_ansi
    from axon.ui.work_list import WorkList
    now = time.time()
    done = N(id="sub-1", status="completed", agent_type="explore", activity="", title="Scan", start_time=now - 50, elapsed_s=40, tokens_consumed=900,
             result_text="Three files.")
    live = N(id="sub-2", status="running", agent_type="general-purpose", activity="Reading x.ts", title="Fix the table", start_time=now - 65,
             elapsed_s=0, tokens_consumed=2500)
    work = WorkList(N(subagents=N(all_tasks=lambda: [done, live])))
    main, first = (strip_ansi(r) for r in work.rows(100))                      # what has ended left at once
    assert main.startswith("  ● main ") and work.hits == {0: "", 1: "sub-2"}
    assert first.startswith("  ○ general-purpose  Fix the table · Reading x.ts") and first.endswith("1m 05s · ↓ 2.5k tokens")
    assert all(len(strip_ansi(r)) <= 44 for r in work.rows(44)) and "tokens" not in strip_ansi(work.rows(44)[1])
    work = WorkList(N(subagents=N(all_tasks=lambda: [done])))
    assert work.rows(100) == []
    work.open("sub-1")                                                         # the one on screen stays, until one goes back
    seen = strip_ansi(work.rows(100)[1])
    assert seen.startswith("  ● explore  Scan · Three files.") and seen.endswith("done · 40s")
    assert work.back() and work.rows(100) == []


def test_a_long_list_moves_with_the_choice():
    import time
    from types import SimpleNamespace as N
    from axon.ui.theme import strip_ansi
    from axon.ui.work_list import WorkList
    tasks = [N(id=f"sub-{i}", status="running", agent_type="explore", activity="", title=f"Part {i}", start_time=time.time() + i, elapsed_s=0,
               tokens_consumed=0) for i in range(9)]
    work = WorkList(N(subagents=N(all_tasks=lambda: tasks)))
    text = "\n".join(strip_ansi(r) for r in work.rows(80, 4))
    assert "Part 0" in text and "Part 3" in text and "Part 4" not in text and "5 more below" in text
    for _ in range(9):
        assert work.nav("down", True)
    text = "\n".join(strip_ansi(r) for r in work.rows(80, 4))
    assert "❯ ○ explore  Part 8" in text and "5 more above" in text and text.count("Part") == 4


def test_footer_agent_selection_opens_feed_and_routes_replies():
    from types import SimpleNamespace as N
    from axon.agent.subagent import SubagentManager
    from axon.ui.footer import PinnedFooter
    from axon.ui.theme import strip_ansi
    mgr = SubagentManager()
    task = mgr.register("Read x", title="Read x")
    task.add_entry("tool", "Read x.ts")
    f = PinnedFooter(N(settings=N(model="m", mode="auto", workspace="."), subagents=mgr), lambda: "")
    assert not f.nav("down", draft_empty=False)           # typing: arrows are not taken
    assert f.nav("down", draft_empty=True) and f.nav("enter", True)
    assert f.reply_to == task.id
    text = "\n".join(f.build(100))
    assert "▸ Read x.ts" in text and "Message general-purpose" in text and "── general-purpose · Read x ──" in strip_ansi(text)
    assert f.nav("esc", True) and f.reply_to is None


def test_filtering_puts_the_cursor_on_what_is_called_that() -> None:
    from axon.ui.picker import SelectItem, Selector
    s = Selector([SelectItem("LM Studio (Local)", "lm", hint="OpenAI-compatible", group="Local"),
                  SelectItem("Azure OpenAI", "az", group="Cloud"), SelectItem("OpenAI", "oa", group="Cloud")])
    s.query = "openai"
    s.refresh_items()
    assert s.current().value == "oa" and [it.value for it in s.items] == ["lm", "az", "oa"]   # the list itself keeps its groups


def test_options_with_long_explanations_all_show_when_the_window_has_room(monkeypatch) -> None:
    from axon import platform as plat
    from axon.ui.picker import SelectItem, Selector
    monkeypatch.setattr(plat, "term_size", lambda: (60, 30))
    s = Selector([SelectItem(n, n, hint="a long explanation that cannot fit beside the name of the option " * 2) for n in "abcd"])
    s.whole_hints = True
    frame = "\n".join(strip_ansi(line) for line in s._frame()[0])
    assert "more" not in frame and all(f" {n}" in frame for n in "abcd")

