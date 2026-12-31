"""Every tool call is one block in the terminal, the same live, restored and replayed: a dot, the tool, what it does
and the facts, then the command and a short preview. Opened, the block holds all of the input and the output. The
compact level keeps one row per call; detailed and debug keep the full explainer."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon.agent.trace import PermissionDecisionEvent, ToolRationale
from axon.providers.base import (
    LLMCallStart,
    TextDelta,
    ThinkingDelta,
    ToolArgsDelta,
    ToolBatchStart,
    ToolExecutionResult,
    ToolExecutionStart,
    ToolUseBlock,
    ToolUseStart,
    TurnComplete,
    Usage,
)
from axon.session.store import SessionStore
from axon.ui import render, theme, tool_cards
from axon.ui.history_view import format_session_history
from axon.ui.render import Renderer, format_conversation_replay, get_tool_output, tool_output_details
from axon.ui.theme import display_width, strip_ansi

MODEL = "claude-haiku-5-5"
LS_OUT = "\n".join([f"dir{i}/" for i in range(15)] + [f"file{i}.py (1.2K)" for i in range(11)])
ECHO = 'echo "bash works: $(date)"'
SAID = "bash works: Thu Nov 5 19:59:13 IST 2026"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setenv("AXON_NO_TIPS", "1")
    _columns(monkeypatch, 100)


def _columns(monkeypatch, n: int) -> None:
    monkeypatch.setattr(render, "term_width", lambda: n)
    monkeypatch.setattr(theme, "term_width", lambda: n)


def _step(r: Renderer, n: int, stop: str = "tool_use", prompt: str = "test bash and ls") -> None:
    r.on_event(LLMCallStart(iteration=n, max_iterations=9, model=MODEL, message_count=n, tokens_in=3300,
                            user_prompt=prompt if n == 1 else "", mode="bypass"))
    r.on_event(TurnComplete(stop_reason=stop, usage=Usage(input=3300, output=80)))


def _calls(r: Renderer, calls: list[tuple], why: dict[str, tuple[str, str]] | None = None, finish: bool = True,
           order: list[str] | None = None, permission: str = "allow") -> None:
    """One batch: (id, name, input, output, is_error) for each call; results arrive in *order* (default: call order).
    *why* maps a call id to (sentence, source)."""
    why = why or {}
    r.on_event(ToolBatchStart(total_count=len(calls),
                              tools=[ToolUseBlock(id=c[0], name=c[1], input=c[2]) for c in calls]))
    for cid, name, inp, _out, _err in calls:
        if cid in why:
            r.on_event(ToolRationale(id=cid, name=name, text=why[cid][0], source=why[cid][1]))
        r.on_event(ToolExecutionStart(id=cid, name=name, input=inp))
        r.on_event(PermissionDecisionEvent(id=cid, tool=name, outcome=permission, reason="Bypass mode active.",
                                           source="mode"))
    if finish:
        by_id = {c[0]: c for c in calls}
        for cid in order or [c[0] for c in calls]:
            _id, name, inp, out, err = by_id[cid]
            r.on_event(ToolExecutionResult(id=cid, name=name, input={}, content=out, is_error=err))


def _bash_and_ls(level: str = "normal", **kw) -> Renderer:
    r = Renderer(trace_level=level, **kw)
    _step(r, 1)
    _calls(r, [("t1", "Bash", {"command": ECHO, "description": "Try the shell"}, SAID, False),
               ("t2", "Ls", {"path": "."}, LS_OUT, False)],
           why={"t1": ("Run a harmless echo to test Bash", "model-text")})
    return r


def _out(capsys) -> str:
    return strip_ansi(capsys.readouterr().out)


def _call(name: str, content: str = "", inp: dict | None = None, *, error: bool = False, duration: float | None = 0.27,
          **extra) -> tool_cards.CardCall:
    return tool_cards.CardCall(name=name, inp=inp or {}, content=content, is_error=error, duration=duration,
                               **{"hint": "/output 7", **extra})


def _rows(name: str, content: str = "", inp: dict | None = None, *, width: int = 80, preview: bool = True, full: bool = False,
          **kw) -> list[str]:
    """The block of one call; its body rows without the '  ⎿  ' in front of them."""
    rows = tool_cards.call_rows(_call(name, content, inp, **kw), width, preview=preview, full=full)
    assert all(display_width(r) <= width for r in rows)
    plain = [strip_ansi(r).rstrip() for r in rows]
    assert not plain[1:] or plain[1].startswith(f"  {theme.glyph('result')}  ")
    return [plain[0]] + [r[tool_cards.GUTTER:] for r in plain[1:]]


# ─── a step in the timeline ────────────────────────────────────────────────

def test_a_step_is_one_block_per_call_with_air_between(capsys):
    _bash_and_ls()
    rows = [r.rstrip() for r in _out(capsys).splitlines()]
    bash, ls = rows.index("● Bash  Try the shell"), next(i for i, r in enumerate(rows) if r.startswith("● Ls  "))
    assert rows[bash + 1:ls] == [f"  ⎿  $ {ECHO}", f"     {SAID}", ""]
    assert rows[ls].startswith("● Ls  .  15 dirs, 11 files")
    assert re.fullmatch(r"  ⎿  dir0/  dir1/ .*… \+\d+ more · /output \d+", rows[ls + 1])      # one row of names


def test_nothing_but_the_blocks_is_printed_for_a_step(capsys):
    r = _bash_and_ls()
    _step(r, 2)
    out = _out(capsys)
    for gone in ("Turn 1", "Step ", "TOOLS", "ANSWER", MODEL, "tokens", "goes to the model", "go to step", "chosen by", "Run a harmless",
                 "model said", "exact call", "bypass", "choose", "│", "┌"):
        assert gone not in out, gone


def test_what_the_model_says_and_thinks_stands_between_the_calls(capsys):
    r = Renderer(trace_level="normal")
    _step(r, 1)
    r.on_event(ThinkingDelta("The user wants Bash tested. I will run an echo."))
    _calls(r, [("t1", "Bash", {"command": "echo hi"}, "hi", False)])
    r.on_event(LLMCallStart(iteration=2, max_iterations=9, model=MODEL, message_count=3, tokens_in=3900))
    r.on_event(TextDelta("Bash works.\n\nAll of it.\n"))
    r.on_event(TurnComplete(stop_reason="end_turn", usage=Usage(input=3900, output=20)))
    out = _out(capsys)
    assert out.index("✻ Thinking") < out.index("The user wants Bash tested.") < out.index("● Bash  $ echo hi") < out.index("● Bash works.")
    assert "\n  All of it." in out and out.count("● Bash works.") == 1          # one dot per message, not one per paragraph


def test_thinking_is_shown_whole_at_normal_even_when_very_long(capsys):
    long = "word " * 600
    for level in ("normal", "detailed"):
        r = Renderer(trace_level=level, show_thinking=True)
        _step(r, 1)
        r.on_event(ThinkingDelta(long))
        r.on_event(TextDelta("done\n"))
        out = _out(capsys)
        assert "Thinking" in out and out.count("word") >= 600 and "more lines" not in out


def test_blocks_print_in_the_models_order_whatever_finished_first(capsys):
    r = Renderer(trace_level="normal")
    _step(r, 1)
    _calls(r, [("a", "Read", {"path": "a.py"}, "     1→x = 1", False), ("b", "Glob", {"pattern": "*.py"}, "a.py\nb.py", False)],
           order=["b", "a"])
    out = _out(capsys)
    assert out.index("● Read  a.py") < out.index("● Glob  *.py")


# ─── the header row ────────────────────────────────────────────────────────

def test_the_header_says_what_a_command_is_for_and_the_row_below_is_the_command():
    assert _rows("Bash", "ok", {"command": "make -j4 all", "description": "Build all twelve modules"}) == \
        ["● Bash  Build all twelve modules", "$ make -j4 all", "ok"]
    assert _rows("Bash", "ok", {"command": "ls"}) == ["● Bash  $ ls", "ok"]            # nothing to say about it: once, on the header
    script = "set -e\ncd src && python - <<'EOF'\nprint('hi')\nEOF\nls -la\npwd"
    rows = _rows("Bash", "hi", {"command": script, "description": "Run it"}, width=90)
    assert rows[1:4] == ["$ set -e", "  cd src && python - <<'EOF'", "  print('hi')"] and "+3 more lines" in rows[4]
    whole = _rows("Bash", "hi", {"command": script, "description": "Run it"}, width=90, full=True)
    assert whole[1:7] == ["$ set -e", "  cd src && python - <<'EOF'", "  print('hi')", "  EOF", "  ls -la", "  pwd"]
    for preview in (True, False):                    # opening a block leaves its header row as it was
        for inp in ({"command": "ls"}, {"command": "ls", "description": "List"}, {"command": "x " * 90}, {"command": "a\nb"}):
            assert _rows("Bash", "ok", inp, preview=preview, full=True)[0] == _rows("Bash", "ok", inp, preview=preview)[0]
    assert _rows("Bash", "ok", {"command": "ls"}, full=True) == ["● Bash  $ ls", "ok"]
    long = "echo " + "word " * 80
    assert "".join(_rows("Bash", "x", {"command": long}, width=70, full=True)[1:]).count("word") == 80      # wrapped, nothing lost


def _slashes(rows):
    """Windows shows the path separator it uses; the blocks are otherwise identical."""
    return [r.replace("\\", "/") for r in rows]


def test_paths_are_shown_relative_to_the_workspace_and_home_as_tilde(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    home = os.path.expanduser("~")
    inp = {"file_path": f"{tmp_path}/src/axon/registry.py", "offset": 1, "limit": 40}
    assert _slashes(_rows("Read", "     1→x", inp)) == ["● Read  src/axon/registry.py · lines 1-40  1 line"]
    grep = _slashes(_rows("Grep", f"{tmp_path}/src/a.py:3:x", {"pattern": "x", "path": f"{tmp_path}/src"}))
    assert grep == ['● Grep  "x" in src  1 match in 1 file', "src/a.py:3  x"]
    assert _slashes(_rows("Read", "     1→x", {"file_path": f"{home}/notes/todo.md"}))[0].startswith("● Read  ~/notes/todo.md")
    assert tool_cards.tidy_paths(f"cat {tmp_path}/a.txt {home}/b.txt").replace("\\", "/") == "cat a.txt ~/b.txt"
    assert "target.py" in _rows("Read", "1→x", {"file_path": "a/" * 60 + "target.py"}, width=50)[0]


def test_default_options_are_dropped_and_real_ones_shown_where_there_is_room():
    inp = {"pattern": "def f", "path": "src", "output_mode": "content", "head_limit": 60, "-A": 3, "-n": True,
           "glob": "*.py", "-i": True, "type": "py"}
    assert tool_cards.input_options("Grep", inp) == ["glob=*.py", "-i"]            # at most two, no boilerplate
    assert _rows("Grep", "src/a.py:1:def f", inp, width=100)[0].startswith('● Grep  "def f" in src  glob=*.py  -i')
    assert "glob" not in _rows("Grep", "src/a.py:1:def f", inp, width=70)[0]


def test_only_a_call_that_took_a_second_says_how_long():
    assert _rows("Bash", "ok", {"command": "ls"}, duration=0.27)[0] == "● Bash  $ ls"
    assert _rows("Bash", "ok", {"command": "ls"}, duration=3.42)[0] == "● Bash  $ ls  3.4s"


# ─── failures ──────────────────────────────────────────────────────────────

def test_an_error_line_that_comes_twice_is_shown_once_and_a_step_has_the_name_of_its_command():
    from axon.agent.subagent import _short_args
    from axon.ui.tool_cards import CardCall, _error_output
    rows = _error_output(CardCall("Bash"), ["fatal: not a git repository", "", "fatal: not a git repository"], 80)
    assert [strip_ansi(r) for r in rows] == ["fatal: not a git repository"]
    assert _short_args({"command": "npm run build", "description": "Build the app"}) == "Build the app"
    assert _short_args({"command": "npm  run build"}) == "npm run build" and _short_args({"description": "x", "path": "a.py"}) == "a.py"


def test_a_failing_shell_call_shows_the_exit_code_and_its_first_error_line(monkeypatch):
    content = "Command exited with non-zero code 1.\nOutput:\ncat: nofile.txt: No such file or directory\nsecond line"
    rows = _rows("Bash", content, {"command": "cat nofile.txt"}, error=True, duration=2.0)
    assert rows[0] == "● Bash  $ cat nofile.txt  failed · exit 1 · 2.0s"
    assert "cat: nofile.txt: No such file or directory" in rows[1:]
    tool_error = _rows("Read", "File not found: nope.py\nDid you mean a.py?", {"path": "nope.py"}, error=True)
    assert tool_error[0].startswith("● Read  nope.py  failed") and tool_error[1] == "File not found: nope.py"
    monkeypatch.setattr(tool_cards, "ERROR", "<red>")
    monkeypatch.setattr(tool_cards, "RST", "</red>")
    coloured = tool_cards.call_rows(_call("Bash", "Command exited with non-zero code 2.\nboom", {"command": "x"}, error=True), 80)
    assert "<red>●" in coloured[0] and any("<red>boom" in row for row in coloured)      # the dot and the error line


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("width", [30, 50, 80, 130])
def test_error_text_survives_every_width_and_level(width, preview):
    rows = _rows("Bash", "Command exited with non-zero code 1.\nfatal: not a git repository",
                 {"command": "git status --porcelain " + "x" * 200}, error=True, width=width, preview=preview)
    assert "failed" in rows[0] and "fatal" in " ".join(rows[1:])


def test_a_call_that_was_not_allowed_says_so_and_why(capsys):
    denied = _rows("Bash", "Permission Denied: rule Bash(rm:*)", {"command": "rm -rf x"}, error=True, allowed="denied by rule: Bash(rm:*)")
    assert denied == ["● Bash  $ rm -rf x  blocked", "Permission Denied: rule Bash(rm:*)"]
    assert _rows("Bash", "User declined this action.", {"command": "rm x"}, error=True, duration=9.0,
                 allowed="declined by you") == ["● Bash  $ rm x  declined by you"]          # said once, and not how long you read


def test_a_call_that_never_finished_still_gets_a_block(capsys):
    r = Renderer(trace_level="normal")
    _step(r, 1)
    _calls(r, [("t1", "Bash", {"command": "sleep 100"}, "", False)], finish=False)
    r.on_event(LLMCallStart(iteration=2, max_iterations=9, model=MODEL, message_count=3, tokens_in=10))
    assert "● Bash  $ sleep 100  stopped before it finished" in _out(capsys)


def test_an_empty_result_is_said_on_the_header_not_as_an_empty_row():
    for name, inp, content, note in (("Grep", {"pattern": "x"}, "No matches found for pattern 'x'.", "no matches"),
                                     ("Glob", {"pattern": "*.zz"}, "No files matched", "no files matched"),
                                     ("Ls", {"path": "x"}, "(Empty directory)", "empty dir"),
                                     ("Bash", {"command": "true"}, "(Command completed with exit code 0 and no output in 0.1s)",
                                      "no output")):
        rows = _rows(name, content, inp)
        assert len(rows) == 1 and rows[0].endswith(note) and rows[0].count(note) == 1, rows


def test_a_blocking_hook_note_shows_and_a_routine_one_does_not():
    notes = ["hook PreToolUse blocked (1 command)", "hook PostToolUse ran (1 command)"]
    text = "\n".join(_rows("Bash", "ok", {"command": "ls"}, notes=notes))
    assert "PreToolUse blocked" in text and "PostToolUse" not in text
    assert "PostToolUse" in "\n".join(_rows("Bash", "ok", {"command": "ls"}, notes=notes, full=True))


# ─── the preview, per tool ─────────────────────────────────────────────────

def test_command_output_keeps_its_first_and_last_rows():
    out = _rows("Bash", "\n".join(f"line {i}" for i in range(1, 21)), {"command": "seq 20"})[1:]
    assert out == ["line 1", "line 2", "… +17 more lines · /output 7", "line 20"]
    assert _rows("Bash", "a\nb\nc", {"command": "ls"})[1:] == ["a", "b", "c"]           # fits: no pointer
    assert strip_ansi(tool_cards._pointer(1, "", " lines")) == "… +1 more line"


def test_ls_and_glob_are_one_line_of_names_with_a_count_of_the_rest():
    head, names = _rows("Ls", LS_OUT + "\n\n(15 directories, 11 files)", {"path": "."})
    assert head == "● Ls  .  15 dirs, 11 files" and names.startswith("dir0/  dir1/") and "(1.2K)" not in names
    assert re.search(r"… \+\d+ more · /output 7$", names) and "(15 directories" not in names
    glob = _rows("Glob", "\n".join(f"src/m{i}.py" for i in range(40)), {"pattern": "**/*.py"})
    assert len(glob) == 2 and glob[1].startswith("src/m0.py  src/m1.py") and "more · /output 7" in glob[1]


def test_grep_shows_matches_with_file_and_line():
    hits = "\n".join(f"src/f{i}.py:{i + 10}:def f{i}():" for i in range(8))
    rows = _rows("Grep", hits, {"pattern": "def f", "path": "src"})
    assert rows[1:] == ["src/f0.py:10  def f0():", "src/f1.py:11  def f1():", "… +6 more matches · /output 7"]
    assert _rows("Grep", "src/a.py:3:x", {"pattern": "x"})[1:] == ["src/a.py:3  x"]


def test_read_says_how_much_was_read_and_keeps_the_text_for_the_opened_block():
    body = "\n".join(f"{i:>6}→line {i}" for i in range(10, 60))
    inp = {"path": "src/app.py", "offset": 10, "limit": 50}
    assert _rows("Read", body, inp) == ["● Read  src/app.py · lines 10-59  50 lines"]
    opened = "\n".join(_rows("Read", body, inp, full=True))
    assert "line 10" in opened and "line 59" in opened


def test_web_search_lists_result_titles_one_per_row():
    content = "\n".join(f"{i}. Title number {i}\n   https://example.com/{i}\n   snippet" for i in range(1, 7))
    out = _rows("WebSearch", "Search results:\n\n" + content, {"query": "tool use"})[1:]
    assert out == ["Title number 1", "Title number 2", "… +4 more results · /output 7"]


def test_edit_keeps_its_diff_but_collapses_a_long_one():
    old, new = ("\n".join(f"{w} {i}" for i in range(30)) for w in ("old", "new"))
    rows = _rows("Edit", "ok", {"path": "f.py", "old_string": old, "new_string": new}, width=90)
    assert rows[0] == "● Edit  f.py  +30 −30" and len(rows) == 1 + tool_cards.DIFF_BODY_ROWS + 1
    assert sum("- old" in r for r in rows) == 4 and sum("+ new" in r for r in rows) == 4
    assert rows[-1].startswith("… +") and "more lines · /output 7" in rows[-1]
    small = _rows("Edit", "ok", {"path": "f.py", "old_string": "a", "new_string": "b"}, width=90)
    assert not any("more line" in r for r in small)
    whole = _rows("Edit", "ok", {"path": "f.py", "old_string": old, "new_string": new}, width=90, full=True)
    assert sum("- old" in r for r in whole) == 30 == sum("+ new" in r for r in whole)


def test_a_plan_is_one_row_with_the_step_being_done():
    todos = [{"content": "Read it", "status": "completed"}, {"content": "Fix it", "status": "in_progress"}, {"content": "Test it", "status": "pending"}]
    content = "Updated todos\n[x] 1. Read it\n[~] 2. Fix it\n[ ] 3. Test it"
    rows = _rows("TodoWrite", content, {"todos": todos})
    assert len(rows) == 1 and rows[0].startswith("● Tasks  Fix it")
    assert _rows("TodoWrite", "ok", {"todos": [{"content": "a", "status": "pending"}]})[0].startswith("● Tasks  1 item")


@pytest.mark.parametrize("name, inp, content, row", [
    ("TaskCreate", {"subject": "Add a test", "description": "for it"}, "Created task #3: Add a test", "● Tasks  Add a test  added"),
    ("TaskUpdate", {"taskId": "3", "status": "in_progress"}, "Updated task #3 [in_progress] Add a test", "● Tasks  Add a test  started"),
    ("TaskUpdate", {"taskId": "3", "status": "completed"}, "Updated task #3 [completed] Add a test\nNow free to start: #4", "● Tasks  Add a test  done"),
    ("TaskUpdate", {"taskId": "3", "owner": "ann"}, "Updated task #3 [pending] Add a test (owner: ann)", "● Tasks  Add a test (owner: ann)  changed"),
    ("TaskGet", {"taskId": "3"}, "#3 Add a test\nStatus: pending", "● Tasks  Add a test"),
    ("TaskList", {}, "#1 [completed] a\n#2 [pending] b", "● Tasks  2 tasks"),
])
def test_a_call_on_the_task_list_is_one_row_with_the_task_and_what_happened_to_it(name, inp, content, row) -> None:
    rows = _rows(name, content, inp)
    assert len(rows) == 1 and rows[0].startswith(row), rows


# ─── running, queued and opened ────────────────────────────────────────────

def test_a_running_command_shows_what_it_printed_last_and_how_long_it_runs():
    printed = "\n".join(f"step {i} of 12" for i in range(1, 9))
    call = dict(state="running", duration=12.3)
    rows = _rows("Bash", printed, {"command": "make", "description": "Build"}, **call)
    assert rows[0].endswith("Bash  Build  12s") and rows[1] == "$ make"
    assert rows[-1] == "step 8 of 12" and "step 1 of 12" not in rows and len(rows) <= 2 + tool_cards.LIVE_ROWS
    opened = _rows("Bash", printed, {"command": "make", "description": "Build"}, full=True, **call)
    assert opened[2:] == [f"step {i} of 12" for i in range(1, 9)]
    stopped = _rows("Bash", printed, {"command": "make"}, state="stopped", duration=3.0)
    assert "stopped before it finished" in stopped[0] and stopped[-1] == "step 8 of 12"       # what it said until then stays


def test_the_dot_blinks_while_a_call_runs_and_a_queued_one_is_hollow():
    dots = {tool_cards.call_rows(_call("Bash", "", {"command": "x"}, state="running", duration=i * tool_cards.BLINK_S + 0.1), 60)[0].count("●")
            for i in range(2)}
    assert dots == {0, 1}
    assert strip_ansi(tool_cards.call_rows(_call("Bash", "", {"command": "x"}, state="queued"), 60)[0]).startswith("○ Bash")


def _agent(**kw) -> SimpleNamespace:
    return SimpleNamespace(**{"status": "running", "background": False, "result_text": "", "worktree_note": "", "tool_calls": 3, "run_tool_calls": 3,
                              "run_tokens": 18_500, "tokens_consumed": 18_500, "timeline": [
                                  {"kind": "step", "text": "Step 1 · asking m"}, {"kind": "tool", "text": "Read a.py"},
                                  {"kind": "result", "text": "x = 1"}, {"kind": "tool", "text": "Bash pytest"}], **kw})


def test_a_subagents_block_shows_its_steps_live_and_all_of_them_when_opened():
    inp = {"description": "Check the tests", "prompt": "Run them", "subagent_type": "explore", "name": "scout", "run_in_background": False}
    running = _rows("Task", "", inp, state="running", agent=_agent())
    assert running[1:] == ["Read a.py", "Bash pytest"]
    opened = "\n".join(_rows("Task", "", inp, state="running", agent=_agent(), full=True))
    assert "Run them\nname scout" in opened and "▸ Read a.py" in opened and "↳ x = 1" in opened
    assert "asking m" not in opened and "background" not in opened
    done = _rows("Task", "[Subagent #1 Result (x) | 7,491 tokens (in: 7,484)]:\nFound the bug.\n\nIn a.py\n\n[Run: done · 8.1s · full report: /x/1.md]", inp,
                 agent=_agent(status="completed", result_text="Found the bug.\n\nIn a.py"))
    assert done[0].endswith("3 tool calls · 18.5k tokens") and done[1:] == ["Found the bug.", "In a.py"]     # none of what only the model needs
    behind = _rows("Task", "Started subagent #1 in the background. Its report will arrive as a message.", inp, agent=_agent(background=True))
    assert len(behind) == 1 and behind[0].endswith("in the background")


# ─── widths ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cols", [50, 60, 80, 100, 120])
def test_every_row_fits_the_terminal_without_breaking_words(cols, capsys, monkeypatch):
    _columns(monkeypatch, cols)
    r = Renderer(trace_level="normal")
    _step(r, 1)
    r.on_event(ThinkingDelta("A long thought " * 20))
    _calls(r, [("t1", "Bash", {"command": "echo " + "very-long-argument " * 12}, "x" * 300, False),
               ("t2", "mcp__github__search_issues", {"query": "label:bug state:open", "owner": "acme"},
                json.dumps({"total_count": 2, "items": [{"n": 1}, {"n": 2}]}), False),
               ("t3", "Bash", {"command": "false"}, "Command exited with non-zero code 1.\nOutput:\n" + "e" * 200, True)])
    _step(r, 2)
    r.on_event(TextDelta("Answer " * 30 + "\n"))
    out = _out(capsys)
    too_wide = [row for row in out.splitlines() if display_width(row) > cols - 1]
    assert not too_wide, too_wide[:3]
    assert "● Bash" in out and "● github" in out and "failed" in out
    assert "very-long-argu\n" not in out                     # a long word is cut with an ellipsis, never split in two


def test_a_narrow_window_shrinks_the_preview_to_one_row():
    hits = "\n".join(f"src/f{i}.py:{i}:def f{i}():" for i in range(8))
    inp = {"pattern": "def f", "path": "src"}
    assert len(_rows("Grep", hits, inp, width=60)) == 4
    tiny = _rows("Grep", hits, inp, width=44)
    assert len(tiny) == 2 and "/output 7" in tiny[1]


# ─── levels ────────────────────────────────────────────────────────────────

def test_detailed_level_keeps_the_full_explainer(capsys):
    r = Renderer(trace_level="detailed")
    _step(r, 1)
    r.on_event(LLMCallStart(iteration=2, max_iterations=9, model=MODEL, message_count=2, tokens_in=100))
    r.on_event(TurnComplete(stop_reason="tool_use", usage=Usage(input=1, output=1)))
    _calls(r, [("t1", "Bash", {"command": ECHO}, "bash works", False),
               ("t2", "Ls", {"path": "."}, LS_OUT, False)],
           why={"t1": ("Run a harmless echo to test Bash", "model-text")})
    out = _out(capsys)
    assert "◆ Step 2  LLM call · claude-haiku-5-5 · reads 2 messages" in out
    assert "chosen by claude-haiku-5-5 in step 2 · call 1" in out
    assert 'model said: "Run a harmless echo to test Bash"' in out
    assert "runs a shell command" in out and "allowed: bypass mode is on" in out
    assert "exact call · Bash" in out and "exact result sent to the model (26 lines)" in out
    assert "result #1 [t1] (" in out and "goes to the model in step 3" in out


def test_compact_level_is_one_row_per_call_without_gaps(capsys):
    _bash_and_ls("compact")
    rows = [r.rstrip() for r in _out(capsys).splitlines() if r.strip()]
    assert rows == ["● Bash  Try the shell", "● Ls  .  15 dirs, 11 files"]


# ─── /output K and the live phase ──────────────────────────────────────────

def test_output_details_give_the_full_explainer_of_one_call(capsys):
    r = Renderer(trace_level="normal")
    _step(r, 1)
    r.on_event(LLMCallStart(iteration=2, max_iterations=9, model=MODEL, message_count=2, tokens_in=100))
    _calls(r, [("t1", "Bash", {"command": ECHO}, "bash works", False)],
           why={"t1": ("Run a harmless echo to test Bash", "model-text")})
    _out(capsys)
    last = max(render._TOOL_CALLS)
    details = "\n".join(strip_ansi(row) for row in tool_output_details(last, 100))
    assert "chosen by claude-haiku-5-5 in step 2" in details and 'model said: "Run a harmless echo to test Bash"' in details
    assert "allowed: bypass mode is on" in details
    assert "exact call · Bash" in details and 'echo \\"bash works' in details
    assert "goes to the model in step 3" in details and "took " in details
    assert get_tool_output(last)[2] == "bash works"
    assert tool_output_details(10_000_000) == []


def test_live_phase_follows_the_model_from_choosing_to_running():
    r = Renderer(trace_level="normal")
    _step(r, 1)
    assert r.tool_phase["phase"] == "idle"
    r.on_event(ToolUseStart(id="t1", name="Bash"))
    assert r.tool_phase["phase"] == "selected" and r.tool_phase["tool"] == "Bash"
    r.on_event(ToolArgsDelta(id="t1", fragment='{"command": "ec'))
    r.on_event(ToolArgsDelta(id="t1", fragment='ho hi"}'))
    assert r.tool_phase["phase"] == "input" and r.tool_phase["args"] == '{"command": "echo hi"}'
    r.on_event(ToolBatchStart(total_count=1, tools=[ToolUseBlock(id="t1", name="Bash", input={"command": "echo hi"})]))
    r.on_event(ToolExecutionStart(id="t1", name="Bash", input={"command": "echo hi"}))
    assert r.tool_phase["phase"] == "running" and r.tool_phase["tool"] == "Bash"
    r.on_event(ToolExecutionResult(id="t1", name="Bash", input={}, content="hi"))
    assert r.tool_phase["phase"] == "idle"
    r.on_event(ToolUseStart(id="t2", name=""))
    assert r.tool_phase["phase"] == "choosing"


# ─── restored sessions draw the same blocks ─────────────────────────────────

def _history(tmp_path: Path, trace_level: str = "normal") -> str:
    store = SessionStore(tmp_path, session_dir=tmp_path / "sessions")
    sid = store.open(None)
    store.append("user_message", {"role": "user", "content": "test bash and ls"})
    store.append("assistant_turn", {
        "stop_reason": "tool_use", "text": "Run a harmless echo to test Bash.", "thinking": "Let me test both tools.",
        "tool_uses": [{"id": "t1", "name": "Bash", "input": {"command": ECHO, "description": "Try the shell"}},
                      {"id": "t2", "name": "Ls", "input": {"path": "."}}],
        "model": MODEL, "usage": {"input": 100, "output": 10}, "thinking_s": [0.1],
        "call": {"provider": "Anthropic", "message_count": 1, "tool_count": 25, "tokens_in": 3300}})
    for tid in ("t1", "t2"):
        store.append("permission", {"tool_use_id": tid, "tool": "x", "outcome": "allow", "reason": "Bypass mode active.",
                                    "source": "mode", "approval": None})
    store.append("tool_results", [{"tool_use_id": "t1", "content": SAID,
                                   "is_error": False, "duration_s": 0.27},
                                  {"tool_use_id": "t2", "content": LS_OUT, "is_error": False, "duration_s": 0.0}])
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "Both worked.", "thinking": "", "tool_uses": [],
                                    "model": MODEL, "usage": {"input": 200, "output": 5}, "call": {"message_count": 3}})
    return "\n".join(strip_ansi(r) for r in format_session_history(Path(store._file(sid)), width=100,
                                                                    trace_level=trace_level))


def test_the_restored_view_and_the_replay_draw_the_blocks_of_the_live_view(tmp_path, capsys):
    def blocks(text: str) -> list[str]:
        rows = [re.sub(r" · /(output \d+|transcript)", "", r.rstrip()) for r in text.splitlines()]
        first = next(i for i, r in enumerate(rows) if r.startswith("● Bash"))
        return rows[first:next(i for i, r in enumerate(rows) if "dir0/" in r) + 1]
    history = _history(tmp_path)
    _bash_and_ls()
    live = blocks(_out(capsys))
    assert blocks(history) == live and len(live) == 6
    assert history.index("✻ Thinking") < history.index("● Run a harmless echo") < history.index("● Bash") < history.index("● Both worked.")
    for gone in ("Turn 1", "Step ", "TOOLS", "ANSWER", MODEL, "go to step", "│"):
        assert gone not in history.partition("usage by step")[0], gone
    msgs = [{"role": "user", "content": "test"},
            {"role": "assistant", "content": [{"type": "text", "text": "I will try both."},
                                              {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": ECHO, "description": "Try the shell"}},
                                              {"type": "tool_use", "id": "t2", "name": "Ls", "input": {"path": "."}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": SAID},
                                         {"type": "tool_result", "tool_use_id": "t2", "content": LS_OUT}]}]
    replay = "\n".join(strip_ansi(r) for r in format_conversation_replay(msgs, width=100))
    assert blocks(replay) == live and "● I will try both." in replay
    detailed = "\n".join(strip_ansi(r) for r in format_conversation_replay(msgs, width=90, detail=2))
    assert "● Ls" in detailed and "exact call · Ls" in detailed


def test_the_restored_view_at_detailed_level_keeps_the_explainer(tmp_path):
    history = _history(tmp_path, "detailed")
    assert "chosen by claude-haiku-5-5 (Anthropic) in step 1 · call 1 of 2 · from 25 tools" in history
    assert "exact call · Bash" in history and "exact result sent to the model" in history
    assert "LLM call" in history


def test_a_subagent_keeps_its_name_when_its_kind_has_no_room():
    from axon.ui.tool_cards import CardCall, call_rows
    call = CardCall(name="Task", inp={"description": "Count the lines", "subagent_type": "general-purpose"}, state="running", duration=2.0)
    assert "Count the lines · general-purpose" in strip_ansi(call_rows(call, 80)[0])
    assert "Count the lines  2s" in strip_ansi(call_rows(call, 40)[0])
