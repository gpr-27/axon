"""The prompt under a running turn is the waiting prompt: the same menus, keys, wrapping and list of what works."""
from __future__ import annotations

import time
from types import SimpleNamespace as N

import pytest

from axon import platform as plat
from axon.agent.state import MessageQueue
from axon.config import Settings
from axon.ui import input as prompt
from axon.ui.footer import PinnedFooter
from axon.ui.in_flight import InFlightInputListener
from axon.ui.theme import display_width, strip_ansi

CLICK = plat.CLICK_PREFIX


class Turn:
    """A turn with its listener and footer, without a terminal."""

    def __init__(self, workspace, size=(90, 40)) -> None:
        self.stopped: list[str] = []
        self.agent = N(settings=Settings(workspace=workspace, mode="default"), message_queue=MessageQueue(),
                       cancel_current_turn=lambda: self.stopped.append("turn"), steer_state=lambda: "next_step")
        self.agent.set_mode = lambda mode: setattr(self.agent, "settings", self.agent.settings.model_copy(update={"mode": mode}))
        self.size = size
        self.listener = InFlightInputListener(self.agent)
        self.footer = PinnedFooter(self.agent, self.listener.draft)
        self.listener._attach(self.footer)

    def press(self, *keys: str) -> "Turn":
        for key in keys:
            for k in ([key] if key in KEYS or key.startswith((plat.PASTE_PREFIX, CLICK)) else key):
                self.listener.handle_key(k)
        return self

    def rows(self) -> list[str]:
        return [strip_ansi(r) for r in self.footer.build(self.size[0])]

    @property
    def queued(self) -> list[tuple[str, bool]]:
        return [(it.text, it.steer) for it in self.agent.message_queue.items]


KEYS = {"ctrl-j", "home", "end", "enter", "esc", "tab", "up", "down", "left", "right", "shift-tab", "backspace", "ctrl-d", "ctrl-c", "ctrl-r", "ctrl-x", "ctrl-s", "alt-p"}


@pytest.fixture
def turn(tmp_path, monkeypatch):
    t = Turn(tmp_path)
    monkeypatch.setattr(plat, "term_size", lambda *a, **k: t.size)
    monkeypatch.setattr(prompt, "_SESSION_HISTORY", [])
    return t


def test_a_slash_opens_the_command_menu_under_the_input_while_axon_works(turn):
    rows = turn.press("/co").rows()
    at = next(i for i, r in enumerate(rows) if "❯ /co" in r)
    assert set(rows[at + 1].strip()) == {"─"} and "/" in rows[at + 2] and "tab complete" in "\n".join(rows)
    assert not any("shift+tab to cycle" in r for r in rows)              # the menu stands right under the text
    turn.press("st").rows()
    assert turn.press("enter").queued == [] and turn.listener.draft() == ""      # /cost answers at once
    assert any("shift+tab to cycle" in r for r in turn.rows())


def test_the_menu_is_used_with_the_keys_and_the_mouse(turn):
    first = turn.press("/").rows()
    turn.press("down", "down", "tab")
    assert turn.listener.draft().startswith("/") and len(turn.listener.draft()) > 2
    turn.press("esc", "/")
    assert turn.rows() == first
    at = next(i for i, r in enumerate(first) if "/model" in r)
    turn.footer.click(at, 6)
    assert turn.listener.draft() == "/model "
    turn.press("esc", "/", "esc")                                        # the first Esc closes the menu, the next one clears
    assert turn.listener.draft() == "/" and not turn.stopped
    turn.press("esc")
    assert turn.listener.draft() == "" and not turn.stopped
    assert turn.press("esc").stopped == ["turn"]


def test_files_are_offered_after_an_at_sign(turn, tmp_path):
    (tmp_path / "notes.md").write_text("x", encoding="utf-8")
    prompt.match_files("", tmp_path)                                     # the list of files is made in the background
    end = time.monotonic() + 5
    turn.press("read @not")
    while time.monotonic() < end and not any("notes.md" in r for r in turn.rows()):
        time.sleep(0.05)
        turn.press("e", "backspace")
    turn.press("tab")
    assert turn.listener.draft() == "read @notes.md "


def test_the_input_grows_with_the_text_and_keeps_the_cursor_in_view(turn):
    before = len(turn.rows())
    turn.press("word " * 60)
    rows = turn.rows()
    assert len(rows) >= before + 3 and all(display_width(r) < 90 for r in rows)
    assert " ".join(" ".join(r.replace("❯", "") for r in rows).split()).count("word") == 60
    row, col = turn.footer.cursor
    assert rows[row].rstrip() == rows[row][:col].rstrip()
    turn.press("word " * 400)
    assert len(turn.rows()) <= turn.size[1] // 2
    assert "word" in turn.rows()[turn.footer.cursor[0]]


def test_a_long_paste_is_a_chip_and_goes_out_whole(turn):
    pasted = "\n".join(f"line {i}" for i in range(40))
    turn.press("look: ", plat.PASTE_PREFIX + pasted)
    assert "[Pasted text #1 +40 lines]" in "\n".join(turn.rows())
    assert turn.press("enter").queued == [(f"look: {pasted}", True)]
    assert prompt._SESSION_HISTORY[-1] == "look: [Pasted text #1 +40 lines]"
    turn.press("up")                                     # taken back: one chip again, not forty rows
    assert "[Pasted text #1 +" in "\n".join(turn.rows()) and not turn.queued
    turn.press("enter")
    assert "line 39" in turn.queued[0][0]


def test_new_lines_and_the_keys_of_a_line_work_as_between_turns(turn):
    turn.press("one", "ctrl-j", "two\\", "enter", "three", "home", ">", "end", "!", "enter")
    assert turn.queued == [("one\ntwo\n>three!", True)]


def test_main_typed_in_a_subagents_conversation_only_goes_back(turn, monkeypatch):
    from axon.ui.work_list import WorkList
    opened = ["sub-1"]
    monkeypatch.setattr(WorkList, "back", lambda self: bool(opened and opened.pop()))
    assert turn.press("/main", "esc", "enter").queued == [] and not opened
    turn.press("/main", "esc", "enter")
    assert turn.queued == [("/main", False)]              # nothing was open: the command itself


def test_what_is_for_axon_waits_and_what_is_for_the_model_does_not(turn):
    turn.press("also test it", "enter", "!ls", "enter", "# use tabs", "enter", "/compact", "enter")
    assert turn.queued == [("also test it", True), ("!ls", False), ("# use tabs", False), ("/compact", False)]


def test_up_brings_back_the_waiting_message_then_earlier_prompts(turn):
    turn.press("first", "enter", "second", "enter", "up")
    assert turn.listener.draft() == "second" and turn.queued == [("first", True)]
    turn.press("esc")
    turn.agent.message_queue.items.clear()
    turn.press("up")
    assert turn.listener.draft() == "second"                             # what was cleared or sent is in the history


def test_shift_tab_changes_the_mode_once_it_is_left_alone(turn):
    turn.press("shift-tab", "shift-tab")
    assert "plan mode on" in "\n".join(turn.rows()) and turn.agent.settings.mode == "default"
    turn.listener._settle_mode()
    assert turn.agent.settings.mode == "default"                         # still on the way
    turn.listener._mode_due = time.monotonic() - 0.1
    turn.listener._settle_mode()
    assert turn.agent.settings.mode == "plan" and "plan mode on" in "\n".join(turn.rows())


def test_keys_that_need_the_whole_terminal_say_so_and_ctrl_d_never_leaves(turn):
    assert "when Axon has finished" in "\n".join(turn.press("alt-p").rows())
    turn.press("ctrl-d", "ctrl-d", "ab", "left", "ctrl-d")
    assert turn.listener.draft() == "a" and not turn.stopped


def test_the_list_opens_with_keys_and_clicks_and_typing_goes_to_who_is_open(turn, monkeypatch):
    from axon.agent import subagent
    mgr = subagent.SubagentManager()
    turn.agent.subagents = mgr
    one, two = mgr.register("Read x", title="Read x"), mgr.register("Read y", title="Read y")
    sent = []
    monkeypatch.setattr(subagent, "user_message", lambda agent, to, text: sent.append((to, text)) or ("queued", one))
    rows = turn.rows()
    at = next(i for i, r in enumerate(rows) if r.startswith("  ● main"))
    assert "Read x" in rows[at + 1] and "Read y" in rows[at + 2]
    assert turn.footer.click(at + 2, 10) and turn.footer.reply_to == two.id
    assert any("── general-purpose · Read y ──" in r for r in turn.rows())
    turn.press("hello", "enter")
    assert sent == [(two.id, "hello")] and turn.queued == []
    turn.press("!ls", "enter")
    assert turn.queued == [("!ls", False)]                               # a command is never a message
    turn.press("esc")
    assert turn.footer.reply_to is None and not turn.stopped
    turn.press("down", "enter")
    assert turn.footer.reply_to == one.id


def test_a_draft_with_a_paste_goes_on_in_the_next_prompt(turn, monkeypatch):
    monkeypatch.setattr(prompt, "_RESIZE_DRAFT", None)
    turn.press("see ", plat.PASTE_PREFIX + "x\n" * 30)
    turn.listener._thread = N(is_alive=lambda: False)
    turn.listener._footer = None
    turn.listener.__exit__(None, None, None)
    text, _pos, pastes = prompt._RESIZE_DRAFT
    assert text.startswith("see [Pasted text #1") and pastes[1] == "x\n" * 30


def test_a_sent_message_is_shown_in_full_and_wrapped_as_it_was_typed():
    text = "Please read the whole module, " * 8 + "then tell me what is wrong."
    rows = [strip_ansi(r) for r in prompt.format_user_prompt_banner(text, max_w=70).splitlines()]
    assert len(rows) > 3 and all(display_width(r) <= 70 for r in rows)
    assert " ".join(" ".join(rows).replace("›", "").split()) == " ".join(text.split())
    assert len(prompt.format_user_prompt_banner(text, max_w=70, max_rows=3).splitlines()) == 3


def _drawn(text: str, cols: int = 60) -> "prompt.EditorState":
    st = prompt.EditorState(buf=text, pos=len(text))
    prompt.build_frame(st, prompt.PromptChrome(), (cols, 30))
    return st


def test_the_mouse_selects_in_the_prompt_and_keys_act_on_it(monkeypatch):
    from axon.ui import fullscreen
    copied: list[str] = []
    monkeypatch.setattr(fullscreen, "_SCREEN", N(copy=copied.append))
    st = _drawn("read this file please")
    ed, left = prompt.PromptEditor(st), st.text_at[2]
    st.drag(f"{plat.SELECT_PREFIX}1:{left + 8}:1:{left + 5}:0")                       # to the left as well
    assert st.buf[slice(*st.marked)] == "this" and copied == []
    assert "\033[7mt" in "\n".join(prompt.build_frame(st, prompt.PromptChrome(), (60, 30))[0])
    st.drag(f"{plat.SELECT_PREFIX}1:{left + 5}:1:{left + 8}:1")
    assert copied == ["this"]
    ed.handle("ctrl-c")
    assert copied == ["this", "this"] and st.buf == "read this file please"            # copies, and does not clear the prompt
    ed.handle("m")
    ed.handle("y")
    assert st.buf == "read my file please" and st.marked is None
    prompt.build_frame(st, prompt.PromptChrome(), (60, 30))
    st.click(1, left + 9)
    st.click(1, left + 9)
    assert copied[-1] == "file"
    st.click(1, left + 9)
    assert copied[-1] == "read my file please"
    ed.handle("backspace")
    assert st.buf == ""
    st.undo and ed.handle("ctrl-_")
    st.set_text("abc")
    st.marked = (0, 2)
    ed.handle("left")
    assert st.marked is None and st.buf == "abc"                                      # moving on only lets go of it


def test_a_selection_crosses_wrapped_rows_and_takes_a_chip_as_a_whole(monkeypatch):
    from axon.ui import fullscreen
    monkeypatch.setattr(fullscreen, "_SCREEN", None)
    st = _drawn("word " * 30, 40)
    left = st.text_at[2]
    st.drag(f"{plat.SELECT_PREFIX}1:{left}:99:200:1")
    assert st.marked == (0, len(st.buf))
    st.drag(f"{plat.SELECT_PREFIX}0:3:1:9:1")                                         # begun on the rule: not on the text
    st = _drawn("see [Image #1] now")
    st.drag(f"{plat.SELECT_PREFIX}1:{left + 6}:1:{left + 7}:1")
    assert st.buf[slice(*st.marked)] == "[Image #1]"


def test_the_prompt_of_a_running_turn_can_be_selected_too(turn):
    rows = turn.press("keep this").rows()
    at = next(i for i, r in enumerate(rows) if "❯ keep this" in r)
    x = rows[at].index("keep")
    turn.footer.click(at, x)
    turn.footer.drag((at, x), (at, x + 4), True)
    turn.press("backspace")
    assert turn.listener.draft() == "this"
