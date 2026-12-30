"""Live command output, the wording of the permission question, Ctrl+R, the effort keys, mistyped subcommands."""
from __future__ import annotations

from types import SimpleNamespace

from axon import cli
from axon.permissions.engine import PermissionEngine
from axon.providers.base import ToolExecutionStart
from axon.ui import approve, input as ui_input
from axon.ui.keybindings import default_bindings
from axon.ui.render import Renderer, error_lines
from axon.ui.theme import strip_ansi
from axon.ui.tool_cards import CardCall, call_rows, exit_text


def test_the_last_rows_of_a_running_command_are_shown():
    for level in ("normal", "detailed"):
        r = Renderer(trace_level=level)
        r.on_event(ToolExecutionStart(id="c1", name="Bash", input={"command": "make"}))
        r.on_tool_output("gone", "not shown\n")
        r.on_tool_output("c1", "".join(f"row {i}\n" for i in range(8)) + "10%\r")
        r.on_tool_output("c1", "20%")
        if level == "normal":                                   # in the block of the call itself
            rows = [strip_ansi(row) for row, _uid in r._live_calls(60, 30)][-4:]
            assert [x.split()[-1] for x in rows] == ["5", "6", "7", "20%"]
        else:                                                   # under the status line, as before
            assert [strip_ansi(x).split()[-1] for x in r._output_tail(60, 30)] == ["4", "5", "6", "7", "20%"]
            assert r._output_tail(60, 10) == []                 # a low window keeps its rows


def test_a_failed_command_without_output_says_only_that():
    call = CardCall("Bash", {"command": "make"}, content="Command exited with non-zero code 3 and no output.", is_error=True)
    assert [strip_ansi(x) for x in call_rows(call, 60)] == ["● Bash  $ make  failed · exit 3"]
    assert exit_text(-9) == "killed by SIGKILL" and exit_text(3) == "exit 3"


def test_a_failed_command_shows_the_problem_and_its_last_line():
    short = CardCall("Bash", {"command": "pytest"}, content="Command exited with non-zero code 1.\nOutput:\nE   assert 1 == 2\n1 failed in 0.1s")
    assert [strip_ansi(x) for x in call_rows(short, 60)][1:] == ["  ⎿  E   assert 1 == 2", "     1 failed in 0.1s"]
    text = "Command exited with non-zero code 1.\nOutput:\n" + "\n".join(["collecting", "test_a.py .F", "E   assert 1 == 2", "more", "1 failed, 1 passed in 0.1s"])
    rows = [strip_ansi(x) for x in call_rows(CardCall("Bash", {"command": "pytest"}, content=text, hint="/output 4"), 60)]
    assert rows[1:] == ["  ⎿  E   assert 1 == 2", "     … +3 more lines · /output 4", "     1 failed, 1 passed in 0.1s"]


def test_the_session_answer_names_what_it_covers(monkeypatch):
    rule = SimpleNamespace(tool="Bash", pattern="npm test:*", exact=False)
    monkeypatch.setattr(PermissionEngine, "session_rule_for", staticmethod(lambda *a: rule), raising=False)
    assert approve.session_label("Bash", {"command": "npm test -- -x"}) == "`npm test`"
    rule.exact = True
    assert approve.session_label("Bash", {}) == "this exact command"
    monkeypatch.setattr(PermissionEngine, "session_rule_for", staticmethod(lambda *a: None), raising=False)
    assert approve.session_label("Bash", {}) is None


def test_several_waiting_questions_are_counted(monkeypatch):
    monkeypatch.setattr(approve, "_answered", 0)
    left = iter([3, 2, 1, 1])
    assert [approve._queue_mark(lambda: next(left)) for _ in range(4)] == ["1 of 3", "2 of 3", "3 of 3", ""]


def test_ctrl_r_finds_pasted_text_and_brings_it_back(monkeypatch):
    monkeypatch.setattr("axon.storage.load_paste", lambda i: {"p1": "a zebra crossing"}.get(i))
    st = ui_input.EditorState(history=["[Pasted text #1 +4 lines]", "other"], history_pastes={"[Pasted text #1 +4 lines]": {1: "p1"}})
    st.search_start()
    st.search = "zebra"
    st.search_update()
    st.search_end(accept=True)
    assert st.buf == "[Pasted text #1 +4 lines]" and st.pastes == {1: "a zebra crossing"}


def test_the_effort_keys_exist():
    keys = default_bindings()
    assert "ctrl-x =" in keys["app:effortUp"] and "ctrl-x -" in keys["app:effortDown"]


def test_a_near_miss_of_a_subcommand_is_not_a_prompt(capsys):
    assert cli._nearest("docter", ["doctor", "setup"]) == "doctor"


def test_an_error_says_each_step_once():
    rows = error_lines("Cannot reach it.\nFix: start it.\nFix: start it.")
    assert len(rows) == len(set(rows))


def test_a_usage_limit_wait_counts_down():
    from axon.ui import live_status as ls
    v = ls.View(retry=ls.RetryView(until=3900.0, attempt=1, max_attempts=1, reason="usage limit; going on at 14:00"))
    assert "goes on in 1h05m" in ls._retry_lines(v, 0.0)[0]


def test_the_rewind_menu_goes_back_to_the_chat_before_clear(monkeypatch):
    from axon.ui import picker
    old = SimpleNamespace(index=0, prompt="Chat before /clear", ts=0.0, files_changed=0, resume="s1")
    monkeypatch.setattr(picker.plat, "is_interactive", lambda: True)
    monkeypatch.setattr(picker.Selector, "run", lambda self: self.items[0])
    assert picker.run_rewind_menu([old]) == (old, "")
    assert picker.rewind_point_items([old])[0].badge == ""


def test_copy_writes_a_file_and_bare_btw_shows_the_last_answer(tmp_path, monkeypatch, capsys):
    from axon.commands import code_cmds
    from axon.session.store import SessionStore  # noqa: F401
    (tmp_path / "chat.jsonl").write_text('{"type": "side_question", "data": {"question": "why?", "answer": "because"}}\n')
    agent = SimpleNamespace(settings=SimpleNamespace(workspace=tmp_path),
                            session=SimpleNamespace(active_session_id="x", _file=lambda i: tmp_path / "chat.jsonl"))
    monkeypatch.setattr(code_cmds, "answers", lambda a: ["the answer"])
    code_cmds.handle_copy(agent, "file My Notes.md")
    assert (tmp_path / "My Notes.md").read_text() == "the answer\n"
    code_cmds.handle_copy(agent, "file My Notes.md")
    code_cmds.handle_btw(agent, "")
    out = strip_ansi(capsys.readouterr().out)
    assert "there already" in out and "because" in out


def test_resume_previews_with_space_and_renames(monkeypatch):
    from axon.session import interactive
    from axon.ui import picker
    meta = SimpleNamespace(session_id="s1", created_at=0.0, message_count=2, first_prompt="old name", model="m", tags=[],
                           prompts=["fix the parser"], last_message="done", path=None)
    renamed = []
    store = SimpleNamespace(rename_session=lambda t, sid: renamed.append((t, sid)))

    def run(sel):
        assert sel.on_key(sel, " ")
        assert any("fix the parser" in strip_ansi(x) for x in sel.extra_lines(sel))
        sel.prompt_line = lambda *a, **k: "new name"
        sel.on_key(sel, "ctrl-r")
        return sel.items[0]
    monkeypatch.setattr(picker.plat, "is_interactive", lambda: True)
    monkeypatch.setattr(picker.Selector, "run", run)
    assert interactive.pick_session([meta], store=store) == "s1" and renamed == [("new name", "s1")]
