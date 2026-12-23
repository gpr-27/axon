"""The terminal side of the session lease: "continue anyway" takes the session over, and ending a session frees it."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon import cli
from axon.features import sdk
from axon.session import lease
from axon.session.lease import SessionBusyError
from test_session_safety import _opts, _saved_session, axon_home, other  # noqa: F401 - fixtures


@pytest.mark.parametrize("answer", ["c", None])
def test_continue_anyway_takes_the_session_over(workspace: Path, other, answer, monkeypatch, capsys) -> None:  # noqa: F811
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    agent = sdk.build_agent(_opts(workspace))
    tty = SimpleNamespace(isatty=lambda: answer is not None)
    monkeypatch.setattr(sys, "stdin", tty)
    if answer:
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
        monkeypatch.setattr("builtins.input", lambda _q: (other.do("store.append_user('typed meanwhile')"), answer)[1])
    assert cli._resume(agent, sid, lambda _m: None, replay=False) is True
    if answer:
        assert "typed meanwhile" in str(agent.conversation.messages)
    else:
        assert "It continues here" in capsys.readouterr().err
    agent.session.append_user("from here")
    assert other.do("store.append_user('late')").startswith("SessionBusyError")
    assert "from here" in transcript.read_text() and "late" not in transcript.read_text()
    agent.end_session()
    assert lease.holder(transcript.parent) is None


def test_a_message_refused_after_a_takeover_leaves_no_trace(workspace: Path, other) -> None:  # noqa: F811
    """The model would otherwise see it on the next turn, although it was refused and is not in the transcript."""
    sid, transcript = _saved_session(workspace)
    agent = sdk.build_agent(_opts(workspace, resume=sid))
    before = list(agent.conversation.messages)
    other.do(f"store.open({sid!r})")
    other.do("store.take_over()")
    with pytest.raises(SessionBusyError, match="Resume it again"):
        agent.run_turn("refused message")
    assert agent.conversation.messages == before
    assert "refused message" not in transcript.read_text()
