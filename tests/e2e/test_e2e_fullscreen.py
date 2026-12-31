"""
End-to-end tests of the full-screen mode: the real CLI in a pseudo-terminal, real SGR mouse reports, and what is on the
screen according to a terminal emulator.
"""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip("needs POSIX signals and terminals", allow_module_level=True)

import os
import re
import signal
import time

from fake_llm import script_from_rules
from fullscreen_term import CLEAN, FullPty, open_full, save_screen
from harness import AxonEnv
from test_e2e_d_helpers import posix_only
from test_e2e_lead_agents import _rule, _write_rule

pytestmark = [pytest.mark.e2e, posix_only]

LOOP = "for i in $(seq 1 30); do echo line-$i; done"
THOUGHT = "\n".join(f"thought number {i}" for i in range(14))
CALL = r"● Bash  \$ for i in"                                 # the block of `tool()`
OPEN = r"line-5\b"                                            # a row of its output that shows only while it is open


def tool(cmd: str = LOOP) -> dict:
    return {"tool": "Bash", "args": {"command": cmd}}


@pytest.fixture
def opened(axon_env: AxonEnv):
    """A session with one finished turn: a long thought, a tool call with 30 rows of output, an answer."""
    axon_env.llm.enqueue([{"thinking": THOUGHT}, {"text": "Running it."}, tool()], [{"text": "ALL-DONE"}])
    axon_env.axon_home.mkdir(parents=True, exist_ok=True)
    (axon_env.axon_home / "mode-notice-shown").touch()      # the first-run notice would push the block off the screen
    s = open_full(axon_env)
    try:
        s.ask("go")
        s.until("ALL-DONE")
        s.idle()
        s.settle()
        yield s
    finally:
        s.close()


def test_window_belongs_to_axon_and_the_mouse_is_on_all_the_time(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([{"text": "part one"}, {"delay": 2.0}, {"text": " part two"}])
    s = open_full(axon_env)
    try:
        s.until(lambda: s.term.state() == {"alt": True, "mouse": [1000, 1002, 1006], "cursor": True, "paste": True})
        s.ask("go")
        s.until("part one")
        assert s.term.state()["mouse"] == [1000, 1002, 1006]
        assert "❯ Add a message" in s.text()                  # the prompt box stays during the turn
        s.until("part two")
        s.idle()
        off = s._raw.decode("utf-8", "replace")
        assert "\x1b[?1000l" not in off and "\x1b[?1049l" not in off
    finally:
        s.close()


def test_click_opens_and_closes_a_tool_call(opened: FullPty) -> None:
    s = opened
    save_screen(s, "1-timeline")
    assert not re.search(OPEN, s.text())
    y = s.click(CALL)
    s.until(OPEN)
    save_screen(s, "2-tool-call-open")
    assert re.search(CALL, s.rows()[y - 1])                   # it opened where it was clicked
    assert "Ask anything" in s.text()                         # and the prompt is still there
    s.click(CALL)
    s.until(OPEN, gone=True)
    s.until("ALL-DONE")


def test_click_opens_and_closes_a_thinking_block(opened: FullPty) -> None:
    s = opened
    assert "thought number 9" not in s.text()
    s.click(r"thought number 1")
    s.until(r"thought number 9")
    s.click(r"thought number 2")
    s.until(r"thought number 9", gone=True)
    s.until(r"\+\d+ rows · click to open")


def test_click_opens_and_closes_a_long_command_output(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([{"text": "forty numbers"}])
    s = open_full(axon_env)
    try:
        s.ask("!seq 101 140")
        s.until("forty numbers")
        s.idle()
        s.settle()
        assert "110" not in s.text().split()
        s.click(r"rows · click to open")
        s.until(lambda: "110" in s.text().split())
        s.click(r"^ *105$", x=2)
        s.until(lambda: "110" not in s.text().split())
        assert "click to open" in s.text()
    finally:
        s.close()


def test_click_opens_and_closes_a_subagent(axon_env: AxonEnv) -> None:
    axon_env.llm.default_script = script_from_rules(_rule(delay=0.5, run_in_background=False))
    s = open_full(axon_env)
    try:
        s.ask("start the survey")
        s.until("main idle now", timeout=40)
        s.idle()
        s.settle()
        assert "job survey" not in s.text()
        s.click(r"● Agent  Survey")
        s.until("job survey")                                 # what it was asked to do
        s.click(r"● Agent  Survey")
        s.until("job survey", gone=True)
    finally:
        s.close()


def test_wheel_scrolls_and_a_click_after_scrolling_hits_the_right_block(opened: FullPty) -> None:
    s = opened
    s.click(CALL)
    s.until(OPEN)
    s.send("\x1b[F")
    s.until("ALL-DONE")
    s.wheel(up=True, times=30)
    s.until(r"rows? below")
    s.settle()
    assert "Axon v" in s.text()                               # the top of the timeline
    s.click(r"thought number 1")
    s.until("thought number 9")
    s.wheel(up=False, times=40)
    s.until(lambda: "ALL-DONE" in s.text() and "below" not in s.rows()[-1])      # back at the end: the hint is gone


def test_new_output_does_not_pull_the_view_down(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([tool()], [{"text": "\n\n".join(f"para {i}" for i in range(25))}, {"delay": 3.0},
                                    {"text": "\n\nTHE-END"}])
    s = open_full(axon_env)
    try:
        s.ask("go")
        s.until("para 23")
        s.wheel(up=True, times=30)
        s.until("Axon v")
        s.settle(0.1)
        s.click(CALL)                                         # a click while the answer streams
        s.until(OPEN)
        s.settle(0.1)
        seen = s.rows()[:20]
        s.until("new output", timeout=10)
        s.idle()
        assert s.rows()[:20] == seen
        assert "THE-END" not in s.text()
        save_screen(s, "3-scrolled-up")
        s.send("\x1b[F")
        s.until("THE-END")
    finally:
        s.close()


def test_click_after_a_resize(opened: FullPty) -> None:
    s = opened
    s.resize(30, 76)
    s.idle()
    s.settle(0.6)
    assert all(len(r) <= 76 for r in s.rows())
    y = s.click(CALL)
    s.until(OPEN)
    assert re.search(CALL, s.rows()[y - 1])
    s.resize(36, 130)
    s.settle(0.6)
    s.click(CALL)
    s.until(OPEN, gone=True)
    s.send("\x1b[F")
    s.until("ALL-DONE")


def test_a_click_on_the_prompt_changes_nothing_and_leaks_nothing(opened: FullPty) -> None:
    s = opened
    s.send("my draft")
    s.until("my draft")
    before = s.settle()
    s.click(r"❯ my draft")
    s.send("\x1b[<2;5;5M\x1b[<2;5;5m\x1b[<1;5;5M\x1b[<1;5;5m")
    assert s.settle(0.4) == before


def test_the_keyboard_alone_opens_and_closes_blocks(opened: FullPty) -> None:
    s = opened
    s.send("\x0f")                                            # Ctrl+O
    s.until("Blocks")
    s.send("\r")
    s.until(OPEN)
    s.send("\r")
    s.until(OPEN, gone=True)
    s.send("\x1b[A")
    s.settle()
    s.send(" ")
    s.until("thought number 9")
    s.send("\x1b")
    s.until("Blocks", gone=True)
    s.send("hello")
    s.until("❯ hello")
    s.send("\x1b[5~")                                         # Page Up
    s.until(r"rows? below")
    s.send("\x1b[F")
    s.until(r"rows? below", gone=True)


def test_drag_copies_text_and_f2_gives_the_mouse_back(opened: FullPty, axon_env: AxonEnv) -> None:
    s = opened
    y = s.row_of("Running it")
    x = s.rows()[y - 1].index("Running") + 1
    s.send(f"\x1b[<0;{x};{y}M\x1b[<32;{x + 3};{y}M\x1b[<32;{x + 6};{y}M\x1b[<0;{x + 6};{y}m")
    s.until("Copied 7 characters")
    assert (axon_env.root / "clipboard.txt").read_text() == "Running"
    s.send("\x1bOQ")                                          # F2
    s.until("Mouse off")
    assert s.term.state()["mouse"] == []
    s.send("x")
    s.until("❯ x")
    assert s.term.state()["mouse"] == [1000, 1002, 1006]


def test_approval_menu_and_typing_during_a_turn(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([tool("rm -f nothing && echo ran-it")], [{"text": "STREAMING"}, {"delay": 3.0}, {"text": " AFTER"}],
                         [{"text": "SECOND-ANSWER"}])
    s = open_full(axon_env, ("--mode", "default"), rows=26)
    try:
        s.ask("go")
        s.until("Allow Bash")
        s.until("don't ask again")
        s.wheel(up=True, times=3)
        s.until(r"rows? below")
        time.sleep(0.6)                                       # keys right after the question are dropped on purpose
        s.send("y")
        s.until("STREAMING")
        s.send("a queued message")
        s.until("❯ a queued message")
        s.send("\r")
        s.until("queued")
        s.until("SECOND-ANSWER", timeout=30)
        s.idle()
        assert any("a queued message" in str(r.messages) for r in axon_env.llm.completion_requests())
    finally:
        s.close()


def test_fast_typing_keeps_its_order(axon_env: AxonEnv) -> None:
    """Two threads read keys (one only so that the mouse works while nothing asks for input): never out of order."""
    s = open_full(axon_env)
    try:
        text = "abcdefghijklmnopqrstuvwxyz0123456789"
        for pause in (0.0, 0.004, 0.02):
            s.send("/status")
            s.until("❯ /status")
            time.sleep(0.1)
            s.send("\r")
            time.sleep(0.06)                                  # an Enter in the middle of a burst is a pasted newline
            for ch in text:
                s.send(ch)
                time.sleep(pause)
            s.until(f"❯ {text}")
            s.send("\x15")
            s.idle()
            s.settle(0.2)
    finally:
        s.close()


def test_multi_line_paste_and_history(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([{"text": "GOT-IT"}], [{"text": "AGAIN"}])
    s = open_full(axon_env)
    try:
        s.send("line one\x1b\rline two")                      # Alt+Enter
        s.until(r"❯ line one\n\s+line two")
        s.send("\x1b[200~ pasted a\npasted b\x1b[201~")
        s.until(r"line two pasted a\n\s+pasted b")
        s.send("\r")
        s.until("GOT-IT")
        s.idle()
        sent = str(axon_env.llm.completion_requests()[-1].messages[-1])
        assert "line one\\nline two pasted a\\npasted b" in sent
        s.settle()
        s.send("\x1b[A")                                      # Up: the last prompt
        s.until(r"❯ line one\n\s+line two")
    finally:
        s.close()


def test_an_editor_gets_the_terminal_and_gives_it_back(axon_env: AxonEnv, tmp_path) -> None:
    editor = tmp_path / "editor.sh"
    editor.write_text("#!/bin/sh\necho EDITOR-HERE\nsleep 1\nprintf 'written in the editor' > \"$1\"\n")
    editor.chmod(0o755)
    s = open_full(axon_env, extra={"EDITOR": str(editor), "VISUAL": str(editor)})
    try:
        s.send("\x07")                                        # Ctrl+G
        s.until("EDITOR-HERE")
        assert not s.term.alt and s.term.state()["mouse"] == []
        s.until("written in the editor")
        s.until(lambda: s.term.state()["mouse"] == [1000, 1002, 1006])
        assert s.term.alt
    finally:
        s.close()


def test_esc_stops_the_turn(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([{"text": "started"}, {"delay": 20}, {"text": "never"}])
    s = open_full(axon_env)
    try:
        s.ask("go")
        s.until("started")
        s.send("\x1b")
        s.until("Interrupt", timeout=10)
        s.idle()
    finally:
        s.close()


def test_commands_menus_and_the_transcript_view_come_back_to_the_prompt(opened: FullPty) -> None:
    s = opened
    s.ask("/status")
    s.until("Axon status")
    s.idle()
    s.ask("/help")
    s.until("All commands")
    s.send("\x1b[B")
    s.settle()
    s.send("\x1b")
    s.settle(0.5)
    s.send("\x1b")
    s.until("All commands", gone=True)
    s.idle()
    s.settle(0.5)
    s.send("\x06")                                            # Ctrl+F: the transcript viewer
    s.until(r"^Transcript · ")
    s.send("q")
    s.idle()
    assert s.term.state()["alt"] and s.term.state()["mouse"] == [1000, 1002, 1006]


# ─── subagents that work beside the lead ────────────────────────────────────

def test_a_report_wakes_the_lead_and_the_half_typed_line_stays(axon_env: AxonEnv) -> None:
    axon_env.llm.default_script = script_from_rules(_rule())
    s = open_full(axon_env)
    try:
        s.ask("start the survey")
        s.until("main idle now", timeout=20)
        s.idle()
        s.until("1 background task")
        s.send("half a tho")
        s.until("LEAD-SAYS the survey found 7 files", timeout=20)
        s.until(r"✓ Done in .*\n+ *─+\n *❯ half a tho")         # the turn is over and the line is in the prompt again
        text = s.text()
        assert text.count('Background subagent "Survey"') == 1 and "background task" not in text
        assert len(re.findall(r"half a tho", text)) == 1      # one prompt box, nothing left over from the other
        s.send("ught")
        s.until("❯ half a thought")
        s.settle(0.2)
        s.send("\r")
        s.until("› half a thought")
        s.idle()
        assert any("half a thought" in (r.last_user_text() or "") for r in axon_env.llm.completion_requests())
    finally:
        s.close()


def test_a_background_agents_question_is_asked_over_the_idle_prompt(axon_env: AxonEnv) -> None:
    axon_env.llm.default_script = script_from_rules(_write_rule)
    s = open_full(axon_env, ("--mode", "default"))
    try:
        s.ask("start the writer")
        s.until("main idle now", timeout=20)
        s.until("Allow Write", timeout=20)
        s.until("subagent #1")
        s.until("don't ask again")
        assert "Ask anything" not in s.text()                 # the menu is there instead of the prompt
        time.sleep(0.6)
        s.send("y")
        s.until("heard: WROTE", timeout=25)
        s.idle()
        assert "Allow Write?" not in s.text()
        assert (axon_env.workspace / "notes.md").exists()
    finally:
        s.close()


def test_a_note_typed_while_a_subagent_works_reaches_the_lead(axon_env: AxonEnv) -> None:
    axon_env.llm.default_script = script_from_rules(_rule(delay=8.0, run_in_background=False))
    s = open_full(axon_env)
    try:
        s.ask("start the survey")
        s.until("Agent  Survey", timeout=15)
        s.send("HURRY-NOTE")                                  # in the prompt: the agent is a block of the chat like any other
        s.until("❯ HURRY-NOTE")
        time.sleep(0.1)
        s.send("\r")
        s.until("main idle now", timeout=7)                   # the agent itself needs 8 s
        assert any("HURRY-NOTE" in r.all_text() for r in axon_env.llm.completion_requests())
        s.idle()
        s.wheel(up=True, times=3)
        s.until("HURRY-NOTE")                                 # what was typed is in the timeline
        s.send("\x1b[F")
        s.until("LEAD-SAYS the survey found 7 files", timeout=20)
    finally:
        s.close()


# ─── the terminal afterwards ────────────────────────────────────────────────

def test_exit_restores_the_terminal_and_leaves_the_conversation(opened: FullPty) -> None:
    s = opened
    s.ask("/exit")
    assert s.wait(20) == 0
    assert s.term.state() == CLEAN
    assert s.echo_on()
    assert "ALL-DONE" in s.text() and re.search(r"axon --resume \S+", s.text())


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("busy", [False, True])
def test_a_kill_restores_the_terminal(axon_env: AxonEnv, sig: int, busy: bool) -> None:
    axon_env.llm.enqueue([{"text": "started"}, {"delay": 15}, {"text": "never"}])
    s = open_full(axon_env)
    try:
        if busy:
            s.ask("go")
            s.until("started")
        os.kill(s.proc.pid, sig)
        assert s.wait(20) is not None
        assert s.term.state() == CLEAN
        assert s.echo_on()
    finally:
        s.close()


def test_an_exception_restores_the_terminal(axon_env: AxonEnv, tmp_path) -> None:
    """The REPL dies with an unexpected error: normal terminal, and the traceback is readable."""
    boot = tmp_path / "boot"
    boot.mkdir()
    (boot / "sitecustomize.py").write_text(
        "import sys\n"
        "def _arm():\n"
        "    import axon.cli as c\n"
        "    def boom(*a, **k): raise RuntimeError('BOOM-FROM-TEST')\n"
        "    c.process_line = boom\n"
        "    c.drain_queue = boom\n"
        "    real = c._serve_page_requests\n"
        "    state = {'n': 0}\n"
        "    def serve(*a):\n"
        "        state['n'] += 1\n"
        "        if state['n'] > 1: raise RuntimeError('BOOM-FROM-TEST')\n"
        "        return real(*a)\n"
        "    c._serve_page_requests = serve\n"
        "import atexit, threading\n"
        "def wait():\n"
        "    import time\n"
        "    for _ in range(400):\n"
        "        m = sys.modules.get('axon.cli')\n"
        "        if m is not None and hasattr(m, 'main'): return _arm()\n"
        "        time.sleep(0.01)\n"
        "threading.Thread(target=wait, daemon=True).start()\n")
    env = {"PYTHONPATH": f"{boot}{os.pathsep}{axon_env.env['PYTHONPATH']}"}
    s = open_full(axon_env, extra=env)
    try:
        s.ask("anything")
        assert s.wait(20) not in (None, 0)
        assert "BOOM-FROM-TEST" in s.text()
        assert s.term.state() == CLEAN
        assert s.echo_on()
    finally:
        s.close()


def test_ctrl_z_gives_the_shell_a_normal_terminal_and_fg_brings_the_screen_back(axon_env: AxonEnv, tmp_path) -> None:
    """Under a job-control parent, as in a shell: stop, look at the terminal, continue."""
    shell = tmp_path / "shell.py"
    shell.write_text(
        "import os, signal, sys, termios\n"
        "signal.signal(signal.SIGTTOU, signal.SIG_IGN)\n"
        "import fcntl; fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.setpgid(0, 0); os.tcsetpgrp(0, os.getpid()); signal.signal(signal.SIGTTOU, signal.SIG_DFL)\n"
        "    os.execv(sys.executable, [sys.executable, '-m', 'axon', '--mode', 'bypass'])\n"
        "while True:\n"
        "    _p, st = os.waitpid(pid, os.WUNTRACED)\n"
        "    if not os.WIFSTOPPED(st): break\n"
        "    os.tcsetpgrp(0, os.getpgrp())\n"
        "    print('SHELL-PROMPT', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    os.tcsetpgrp(0, pid); os.kill(pid, signal.SIGCONT)\n")
    axon_env.llm.enqueue([{"text": "before stop"}, {"delay": 3}, {"text": " AND-AFTER"}])
    s = FullPty([], {**axon_env.env, "AXON_NO_TIPS": "1", "AXON_TERMINAL_MODE": "fullscreen"}, axon_env.workspace,
                command=[sys.executable, str(shell)])
    try:
        s.idle()
        for busy in (False, True):
            if busy:
                s.ask("go")
                s.until("before stop")
            s.send("\x1a")
            s.until("SHELL-PROMPT")
            s.settle()
            assert s.term.state() == CLEAN
            assert s.echo_on()
            s.send("fg\n")
            s.until(lambda: s.term.alt)
            s.until("AND-AFTER" if busy else "Ask anything")
            assert s.term.state()["mouse"] == [1000, 1002, 1006]
        s.idle()
        s.click("› go")
        s.ask("/exit")
        s.wait(20)
        assert s.term.state() == CLEAN
    finally:
        s.close()


# ─── when full screen is not possible, and the setting ──────────────────────

@pytest.mark.parametrize("extra,kw", [({}, {"term": "dumb"}), ({"AXON_NO_MOUSE": "1"}, {}), ({"AXON_SCREEN_READER": "1"}, {}),
                                      ({}, {"rows": 10, "cols": 60}), ({"AXON_TERMINAL_MODE": "inline"}, {})])
def test_inline_mode_without_stray_characters(axon_env: AxonEnv, extra: dict, kw: dict) -> None:
    axon_env.llm.enqueue([{"text": "INLINE-ANSWER"}])
    s = open_full(axon_env, extra=extra, **kw)
    try:
        s.ask("go")
        s.until("INLINE-ANSWER")
        s.idle()
        raw = s._raw.decode("utf-8", "replace")
        assert "\x1b[?1049h" not in raw
        if "AXON_TERMINAL_MODE" in extra:                      # the prompt takes the mouse only while something is typed
            assert raw.rfind("\x1b[?1000l") >= raw.rfind("\x1b[?1000h")
        else:
            assert "\x1b[?1000h" not in raw and "\x1b[?1002h" not in raw
        assert not s.term.alt
    finally:
        s.close()


def test_the_command_switches_and_the_choice_is_saved(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([tool()], [{"text": "SAME-ANSWER"}])
    s = open_full(axon_env, extra={"AXON_TERMINAL_MODE": ""})
    try:
        assert s.term.alt                                     # full screen is the default
        s.ask("go")
        s.until("SAME-ANSWER")
        s.idle()
        s.ask("/fullscreen off")
        s.until(lambda: not s.term.alt)
        s.idle()
        assert s.term.state()["mouse"] == []
        assert "SAME-ANSWER" in s.text()
        assert '"terminalMode": "inline"' in (axon_env.axon_home / "settings.json").read_text()
        s.ask("/fullscreen on")
        s.until(lambda: s.term.alt)
        s.until("SAME-ANSWER")
        s.idle()
        assert '"terminalMode": "fullscreen"' in (axon_env.axon_home / "settings.json").read_text()
        s.settle()
        s.click(CALL)
        s.until(OPEN)
    finally:
        s.close()


def test_the_command_outside_the_prompt_only_saves_the_choice(axon_env: AxonEnv) -> None:
    """``axon -p "/fullscreen on"`` in a terminal (the web page takes the same path): the window is not taken over."""
    s = FullPty(["-p", "/fullscreen on"], axon_env.env, axon_env.workspace)
    try:
        assert s.wait(30) == 0
        assert "next terminal session" in s.text()
        assert "\x1b[?1049h" not in s._raw.decode("utf-8", "replace") and s.term.state() == CLEAN
        assert '"terminalMode": "fullscreen"' in (axon_env.axon_home / "settings.json").read_text()
    finally:
        s.close()


def test_a_resumed_conversation_is_in_the_timeline_and_opens(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([tool()], [{"text": "OLD-ANSWER"}])
    assert axon_env.run(["-p", "--mode", "bypass", "old question"]).code == 0
    s = open_full(axon_env, ("--mode", "bypass", "--continue"))
    try:
        s.until("OLD-ANSWER")
        s.settle()
        s.click(CALL)
        s.until(OPEN)
    finally:
        s.close()
