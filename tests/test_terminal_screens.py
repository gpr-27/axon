"""What the terminal shows for an approval and for done, denied, interrupted and failed turns (inline mode), and that
a redraw after a resize (ui/history_view.py) closes each turn exactly as the live view did."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

from axon import cli
from axon.ui import approve, render
from axon.ui.history_view import format_session_history
from axon.ui.render import Renderer
from axon.ui.theme import strip_ansi
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent

FOOTER = re.compile(r"^\W*(?:Done\b|✓ Done|✗ |x |· Done|• Done)")
LIVE = {"done": "✓ Done in Ns", "declined": "✗ Declined after Ns", "interrupted": "✗ Interrupted after Ns",
        "failed": "✗ Failed after Ns"}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render, "USAGE_SUMMARY", False)        # the product default (conftest turns it on)
    monkeypatch.setenv("AXON_NO_TIPS", "1")
    monkeypatch.setenv("COLUMNS", "100")


class Boom(FakeProvider):
    def __init__(self, error: BaseException, partial: str = "") -> None:
        super().__init__([])
        self.error, self.partial = error, partial

    def stream(self, *a: Any, **k: Any) -> Any:
        from axon.providers.base import TextDelta
        if self.partial:
            yield TextDelta(self.partial)
        raise self.error


def norm(text: str) -> list[str]:
    return [re.sub(r"\d+\.\d+s", "Ns", line.rstrip()) for line in strip_ansi(text).splitlines() if line.strip()]


def footer(rows: list[str]) -> list[str]:
    """The footer line and what hangs under it."""
    at = max(i for i, r in enumerate(rows) if re.search(r"(Done|Declined|Interrupted|Failed)( in| after|$| ·)", r))
    tail = [r.strip() for r in rows[at:]]
    tip = next((i for i, r in enumerate(tail) if r.startswith("ℹ Tip:")), len(tail))     # tips are live only
    return tail[:tip]


def run(workspace: Path, capsys: pytest.CaptureFixture[str], provider: Any, **kw: Any) -> tuple[Any, list[str]]:
    holder: list[Renderer] = []
    agent = make_agent(provider, workspace, **kw)
    r = Renderer()
    holder.append(r)
    agent.on_event = r.on_event
    agent.renderer = r
    agent.decline_ends_turn = True
    capsys.readouterr()
    cli._run_agent_turn(agent, r, "do the thing", "Turn")
    return agent, norm(capsys.readouterr().out)


def redraw(agent: Any, level: str = "normal") -> list[str]:
    path = cli._session_file(agent, agent.session.active_session_id)
    return norm("\n".join(format_session_history(path, registry=agent.registry, width=96, trace_level=level)))


def bash(command: str = "touch made.txt") -> list[Any]:
    return scripted([("Bash", {"command": command, "description": "Make a file"})], "All set.")


def approving(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(approve.plat, "is_interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *a: answer)


def ask(tool: str, args: dict, decision: Any) -> Any:
    return approve.ask_approval(tool, args, decision.reason)


def scenario(name: str, workspace: Path, capsys: Any, monkeypatch: Any) -> tuple[Any, list[str]]:
    if name == "done":
        return run(workspace, capsys, FakeProvider(scripted("All set.")))
    if name == "declined":
        approving(monkeypatch, "n")
        return run(workspace, capsys, FakeProvider(bash()), mode="default", on_approval=ask)
    if name == "interrupted":
        return run(workspace, capsys, Boom(KeyboardInterrupt(), "Half an ans"))
    return run(workspace, capsys, Boom(RuntimeError("the server said no")))


@pytest.mark.parametrize("name", list(LIVE))
@pytest.mark.parametrize("level", ["normal", "compact"])
def test_redraw_closes_each_turn_like_the_live_view(name, level, workspace, capsys, monkeypatch) -> None:
    agent, live = scenario(name, workspace, capsys, monkeypatch)
    live_footer = footer(live)
    assert live_footer[0].endswith(LIVE[name]), live
    again = footer(redraw(agent, level))
    assert [r.lstrip("└ ") for r in again] == [r.lstrip("└ ") for r in live_footer]
    assert "$" not in "\n".join(live + redraw(agent, level)).replace("$ touch", "")


def test_approval_says_each_thing_once(workspace, capsys, monkeypatch) -> None:
    approving(monkeypatch, "y")
    _, live = run(workspace, capsys, FakeProvider(bash()), mode="default", on_approval=ask)
    text = "\n".join(live)
    prompt = text[text.index("⚠ Allow Bash?"):text.index("✓ Allowed once")]
    print(prompt)
    assert prompt.count("touch made.txt") == 1 and prompt.count("Make a file") == 1
    assert prompt.count("[y]") == 1 and prompt.count("[n]") == 1
    assert "Answers:" not in prompt and "Keys:" not in prompt and "Why asked:" not in prompt
    assert "What: Bash runs this command in your shell; it can run programs" in prompt


def test_plain_no_is_said_once(workspace, capsys, monkeypatch) -> None:
    agent, live = scenario("declined", workspace, capsys, monkeypatch)
    text = "\n".join(live)
    assert text.count("declined by you") == 1 and "Denied" not in text and "User declined" not in text, text
    assert "User declined" not in "\n".join(redraw(agent))


def test_denied_call_with_a_note_gets_no_tick(workspace, capsys, monkeypatch) -> None:
    approving(monkeypatch, "n: not now")               # a No with a note: the turn goes on
    agent, live = run(workspace, capsys, FakeProvider(bash()), mode="default", on_approval=ask)
    assert footer(live)[0].endswith("· Done in Ns"), live
    assert "✓" not in footer(live)[0]
    assert footer(redraw(agent))[0].endswith("· Done in Ns")


def test_interrupted_answer_is_printed_once(workspace, capsys, monkeypatch) -> None:
    agent, live = scenario("interrupted", workspace, capsys, monkeypatch)
    assert "\n".join(live).count("Half an ans") == 1
    assert "\n".join(live).lower().count("interrupted") == 1
    again = "\n".join(redraw(agent))
    assert again.count("Half an ans") == 1 and "[Response interrupted by user]" not in again


def test_failure_is_said_once(workspace, capsys, monkeypatch) -> None:
    agent, live = scenario("failed", workspace, capsys, monkeypatch)
    assert "\n".join(live).count("the server said no") == 1, live
    assert "\n".join(redraw(agent)).count("the server said no") == 1


def test_no_cache_notice_is_said_once(capsys) -> None:
    r = Renderer()
    assert r._new_miss("provider reported no cache usage")
    assert not r._new_miss("provider reported no cache usage")
    assert r._new_miss("the model changed") and r._new_miss("the model changed")


def test_axon_notes_are_never_shown_as_your_message(tmp_path: Path) -> None:
    from axon.session.store import SessionStore
    store = SessionStore(tmp_path, session_dir=tmp_path / "s")
    sid = store.open(None)
    store.append_user("first request")
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "Part", "tool_uses": []})
    store.append_user("[User added while you were working]: extra note\n\n(Your previous reply was cut off here so "
                      "you can read this; do not repeat what you already wrote.)")
    store.append("steer_message", {"text": "extra note"})
    store.append_user("[Stop hook feedback] keep going")
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "Whole.", "tool_uses": []})
    out = "\n".join(norm("\n".join(format_session_history(Path(store._file(sid)), width=90))))
    assert "cut off" not in out and "hook feedback" not in out and "Turn 2" not in out, out
    assert "you added while it worked: extra note" in out
    # a report put in front of the typed words: the record says which words were typed
    store.append_user("[Background note] hidden\n\nsecond request")
    store.append("assistant_turn", {"stop_reason": "end_turn", "text": "Ok.", "tool_uses": []})
    store.append("turn_end", {"stop_reason": "end_turn", "prompt": "second request", "duration_s": 2.0})
    out = "\n".join(norm("\n".join(format_session_history(Path(store._file(sid)), width=90))))
    assert "second request" in out and "hidden" not in out


@pytest.mark.parametrize("name", list(LIVE))
def test_full_screen_shows_the_same_outcome(name, workspace, capsys, monkeypatch) -> None:
    """Full screen draws a restored conversation through Screen.show_history (the same history rows)."""
    from axon.ui.fullscreen import Screen
    agent, live = scenario(name, workspace, capsys, monkeypatch)
    screen = Screen(agent)
    path = cli._session_file(agent, agent.session.active_session_id)
    capsys.readouterr()
    screen.show_history(agent.conversation, path=path)
    out = norm(capsys.readouterr().out)
    if not agent.conversation.messages:       # a failed first prompt is dropped from the model's history
        pytest.skip("show_history draws nothing when the model's history is empty")
    assert footer(out)[0].lstrip("└ ").endswith(LIVE[name]), out
