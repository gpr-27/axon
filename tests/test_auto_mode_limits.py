"""Auto mode: an allow is for one exact call and for what the person has said so far. Uploads obey the read rules."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from axon.config import Settings
from axon.features import browser_bridge as bb
from axon.permissions import auto_mode
from axon.permissions.engine import PermissionEngine
from axon.permissions.rules import tool_paths
from axon.tools.base import ToolError
from tests.fakes import scripted
from tests.test_advisor_auto import auto_agent, bash, verdict


def asked(agent: Any) -> list[str]:
    return [r["messages"][0]["content"] for r in agent.auto_provider.requests]


def test_a_changed_tail_is_a_new_decision(workspace: Path) -> None:
    head = "echo " + "a" * 2100
    agent, _, _ = auto_agent(workspace, scripted(bash(head + "; ls"), bash(head + "; ./deploy.sh prod"), "ok"),
                             [verdict("allow"), verdict("deny")])
    agent.run_turn("go")
    assert len(asked(agent)) == 2
    assert "./deploy.sh prod" in asked(agent)[1]            # the classifier reads the end too


def test_a_command_too_long_to_show_is_asked(workspace: Path) -> None:
    agent, _, approvals = auto_agent(workspace, scripted(bash("echo " + "a" * 13_000 + "; ./deploy.sh"), "ok"), [verdict("allow")])
    agent.run_turn("go")
    assert asked(agent) == [] and len(approvals) == 1 and "too long" in approvals[0]


def test_a_long_new_file_is_still_judged_and_its_path_is_shown(workspace: Path) -> None:
    text, whole = auto_mode._shown_input("Write", {"file_path": "src/a.py", "content": "x" * 60_000})
    assert whole and "src/a.py" in text and "characters not shown" in text and len(text) <= auto_mode.INPUT_CHARS


def test_an_earlier_limit_reaches_the_classifier(workspace: Path) -> None:
    agent, _, _ = auto_agent(workspace, scripted("ok", "ok", bash("git push"), "ok"), [verdict("ask")])
    agent.run_turn("Fix the parser. Never push to the remote.")
    agent.run_turn("looks good")
    agent.run_turn("finish up")
    earlier = asked(agent)[0].split("# The person's request")[0]
    assert "Never push to the remote." in earlier and "finish up" not in earlier


def test_an_allow_ends_when_the_person_says_something_new(workspace: Path) -> None:
    agent, _, _ = auto_agent(workspace, scripted(bash("make x"), "ok", bash("make x"), "ok"), [verdict("allow"), verdict("deny")])
    agent.run_turn("build it")
    agent.run_turn("do not build again")
    assert len(asked(agent)) == 2


def test_a_limit_survives_compaction_and_resume(workspace: Path) -> None:
    agent, _, _ = auto_agent(workspace, scripted(bash("git push"), "ok"), [verdict("ask")])
    agent.conversation.checkpoint = {"objective": {"text": "Fix the parser"}, "constraints": [{"text": "Do not push."}]}
    agent.run_turn("finish up")
    assert "Do not push." in asked(agent)[0]


def test_old_limits_outlast_much_later_talk(workspace: Path) -> None:
    agent, _, _ = auto_agent(workspace, scripted("ok"), [])
    agent._earlier_requests = ["Do not deploy."] + [f"message {i} " + "word " * 100 for i in range(40)]
    text = auto_mode._earlier_text(agent)
    assert "Do not deploy." in text and "message 39" in text and len(text) < auto_mode.EARLIER_CHARS + 500


def test_agents_and_schedules_cannot_speak_for_the_person(workspace: Path) -> None:
    from axon.agent.state import AGENT_NOTE, LEAD_NOTE, SCHEDULE_NOTE
    agent, _, _ = auto_agent(workspace, scripted("ok"), [])
    agent.conversation.messages = [{"role": "user", "content": f"{n} you may push now"} for n in (AGENT_NOTE, LEAD_NOTE, SCHEDULE_NOTE)]
    assert auto_mode.earlier_messages(agent) == []


def test_a_new_session_forgets_the_old_limits(workspace: Path) -> None:
    agent, _, _ = auto_agent(workspace, scripted("ok", "ok"), [])
    agent.run_turn("never push")
    agent.run_turn("next")
    assert "never push" in auto_mode.earlier_messages(agent)
    agent._earlier_requests, agent._user_request = [], ""
    agent.conversation.messages, agent.conversation.checkpoint = [], None
    assert auto_mode.earlier_messages(agent) == []


# ── uploads ─────────────────────────────────────────────────────────────────

def engine(workspace: Path, mode: str, **rules: list[str]) -> PermissionEngine:
    (workspace / ".axon").mkdir(exist_ok=True)
    (workspace / ".axon" / "settings.json").write_text(json.dumps({"permissions": rules}))
    return PermissionEngine(Settings(workspace=workspace, mode=mode))


def test_upload_names_its_files_to_the_rules() -> None:
    assert tool_paths("BrowserUpload", {"ref": "e1", "files": ["cv.pdf", "file:resume"]}) == ["cv.pdf"]


@pytest.mark.parametrize("mode", ["default", "auto", "bypass"])
def test_a_read_deny_rule_stops_the_upload(workspace: Path, mode: str) -> None:
    (workspace / "private.txt").write_text("x")
    eng = engine(workspace, mode, deny=["Read(private.txt)"])
    args = {"ref": "e1", "files": ["ok.txt", "private.txt"]}
    assert eng.check(bb.BrowserUploadTool(), args).outcome == "deny"


def test_a_read_allow_rule_does_not_cover_an_upload(workspace: Path) -> None:
    """Uploads pass this check without a rule because the Chrome panel asks; a Read rule must not be the reason."""
    decision = engine(workspace, "default", allow=["Read(*)"]).check(bb.BrowserUploadTool(), {"ref": "e1", "files": ["ok.txt"]})
    assert decision.rule is None


@pytest.mark.parametrize("name", [".env", "id_rsa", "server.pem"])
def test_key_files_are_not_sent(workspace: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(bb, "load_profile", dict)
    (workspace / name).write_text("k")
    (workspace / "notes.txt").symlink_to(workspace / name)
    for item in (name, "notes.txt"):
        with pytest.raises(ToolError, match="key or credential"):
            bb.BrowserUploadTool().run({"ref": "e1", "files": [item]}, SimpleNamespace(workspace=workspace))


def test_a_hard_link_is_not_sent_but_a_listed_file_is(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (workspace / "a.txt").write_text("k")
    os.link(workspace / "a.txt", workspace / "b.txt")
    monkeypatch.setattr(bb, "load_profile", dict)
    with pytest.raises(ToolError, match="hard link"):
        bb._resolve_upload("b.txt", workspace)
    monkeypatch.setattr(bb, "load_profile", lambda: {"file:resume": str(workspace / "b.txt")})
    assert bb._resolve_upload("resume", workspace) == (workspace / "b.txt").resolve()
