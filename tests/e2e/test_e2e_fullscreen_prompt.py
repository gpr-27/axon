"""
What stands around the prompt in full screen, with real clicks: the rows of subagents and background work, the ``/`` menu,
the box that grows while you type, and the message you sent.
"""
from __future__ import annotations

import re
import sys

import pytest

if sys.platform == "win32":
    pytest.skip("needs POSIX signals and terminals", allow_module_level=True)

from fake_llm import script_from_rules
from fullscreen_term import FullPty, open_full
from harness import AxonEnv
from test_e2e_d_helpers import posix_only

pytestmark = [pytest.mark.e2e, posix_only]

RULE = "─" * 20
LONG = ("Please read the whole parser first and tell me which parts of it would break when a file has more than one million rows, "
        "then look at the lexer, the tests and the notes in the docs folder, and only after that write down what you would change and why")


def _below(s: FullPty) -> str:
    """The rows under the prompt box."""
    rows = s.rows()
    last = max(i for i, r in enumerate(rows) if RULE in r)
    return "\n".join(rows[last + 1:])


def _above(s: FullPty) -> str:
    """The conversation: the rows over the prompt box, joined."""
    rows = s.rows()
    return " ".join(" ".join(rows[:[i for i, r in enumerate(rows) if RULE in r][-2]]).split())


def _box(s: FullPty) -> str:
    """The text of the prompt box, its rows joined."""
    rows = s.rows()
    a, b = [i for i, r in enumerate(rows) if RULE in r][-2:]
    return " ".join(" ".join(rows[a + 1:b]).split())


@pytest.fixture
def busy(axon_env: AxonEnv):
    """A chat with a background command and a background subagent that both go on for a while."""
    def rule(req):
        said, n = req.last_user_text() or "", len(req.tool_results())
        if "Task" not in req.tool_names:                       # the subagent
            return [{"text": "HELPER-LOOKS"}, {"tool": "Bash", "args": {"command": "sleep 30", "description": "Wait a little"}}] if not n else [{"text": "ok"}]
        if "start both" in said and not n:
            return [{"tool": "Bash", "args": {"command": "for i in $(seq 1 60); do echo built-$i; sleep 1; done", "description": "Build the project",
                                              "run_in_background": True}},
                    {"tool": "Task", "args": {"description": "Survey the docs", "prompt": "look at the docs", "subagent_type": "general-purpose",
                                              "run_in_background": True}}]
        return [{"text": "BOTH-RUN"}]
    axon_env.llm.default_script = script_from_rules(rule)
    s = open_full(axon_env)
    try:
        s.ask("start both")
        s.until("BOTH-RUN")
        s.idle()
        s.until(lambda: "Build the project" in _below(s) and "Survey the docs" in _below(s))
        yield s
    finally:
        s.close()


def test_a_row_under_the_prompt_opens_the_work_and_main_comes_back(busy: FullPty) -> None:
    s = busy
    s.click(r"[○●] shell +Build the project")
    s.until("esc goes back to main")
    s.until(r"built-\d")
    assert "BOTH-RUN" not in s.text() and re.search(r"● shell +Build the project", _below(s)) and "○ main" in _below(s)
    s.click(r"[○●] general-purpose +Survey the docs")                    # from one to the other
    s.until("HELPER-LOOKS")
    assert re.search(r"● general-purpose", _below(s)) and not re.search(r"built-1$", s.text(), re.M)
    s.click("○ main")
    s.until(lambda: "● main" in _below(s) and "BOTH-RUN" in _above(s))
    assert "HELPER-LOOKS" not in _above(s)


def test_the_keys_do_the_same(busy: FullPty) -> None:
    s = busy
    s.send("\x1b[B")                                                     # down from an empty prompt: into the rows
    s.settle()
    s.send("\x1b[B\r")
    s.until("esc goes back to main")
    s.send("\x1b")
    s.until(lambda: "● main" in _below(s) and "BOTH-RUN" in _above(s))


def test_what_is_typed_in_a_subagents_view_goes_to_that_subagent(busy: FullPty) -> None:
    s = busy
    s.click(r"[○●] general-purpose +Survey the docs")
    s.until("HELPER-LOOKS")
    s.ask("also read the changelog")
    s.until("waits for its next step")
    s.send("\x1b")
    s.until(lambda: "● main" in _below(s) and "BOTH-RUN" in _above(s))
    assert "also read the changelog" not in _above(s)


def test_the_slash_menu_stands_under_the_prompt_and_a_click_fills_it_in(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([{"text": "STREAMING"}, {"delay": 4.0}, {"text": " AFTER"}])
    s = open_full(axon_env)
    try:
        s.send("/co")
        s.until(lambda: "/compact" in _below(s) and "/context" in _below(s))
        s.click("/context ")
        s.until(lambda: _box(s).startswith("❯ /context"))
        s.send("\x15")
        s.idle()
        s.ask("go")
        s.until("STREAMING")
        s.send("/co")                                                    # the same while Axon works
        s.until(lambda: "/compact" in _below(s))
        assert "AFTER" not in s.text()
        s.send("\x1b")
        s.until(lambda: "/compact" not in _below(s))
        s.until("AFTER")
    finally:
        s.close()


def test_the_box_grows_with_the_text_and_the_sent_message_is_whole(axon_env: AxonEnv) -> None:
    axon_env.llm.enqueue([{"text": "SEEN"}])
    s = open_full(axon_env, cols=90)
    try:
        s.send(LONG)
        s.until(lambda: "what you would change and why" in _box(s))
        assert _box(s) == "❯ " + LONG
        s.send("\r")
        s.until("SEEN")
        s.idle()
        assert LONG in _above(s)
    finally:
        s.close()
