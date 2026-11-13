"""Regression tests for defects found in the audit of the agent package (compaction, auto memory, file changes,
subagents, large inputs, attachments)."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from axon.agent import attachments, auto_memory, compaction, filechanges, large_input
from axon.agent.state import Conversation
from axon.agent.subagent import run_subagent, sync_subagents_for_session
from axon.providers.base import AssistantTurn, ToolUseBlock, Usage
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent


# ── compaction: the background worker ─────────────────────────────────────

def test_background_compaction_worker_ends_quietly_when_its_model_call_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled provider call raises KeyboardInterrupt, which is not an Exception: the thread must not die on it."""
    def cancelled(snapshot: Conversation, instructions: str) -> Any:
        raise KeyboardInterrupt

    class _Agent:
        pass

    bg = compaction.BackgroundCompaction(_Agent(), summarize=cancelled)
    died: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", died.append)
    worker = threading.Thread(target=bg._work, args=(bg._gen, Conversation([]), ""))
    worker.start()
    worker.join(10)
    assert not died
    assert bg._result == (None, None, "")          # reported as a failed summary, like any other error


# ── auto memory: rewriting a topic file ───────────────────────────────────

def test_bullets_keeps_the_lines_above_the_list() -> None:
    head, bullets = auto_memory._bullets("# Conventions\n\nA note written by hand.\n\n- Use tabs\n  in Makefiles\n")
    assert head == ["# Conventions", "A note written by hand."]
    assert bullets == ["Use tabs", "in Makefiles"]


def test_auto_capture_does_not_delete_text_written_above_the_bullets(workspace: Path) -> None:
    assert auto_memory.save_facts(workspace, [auto_memory.Fact("We always use tabs for indentation.", "conventions")])
    path = auto_memory.mf.scope_dir(workspace, "project") / auto_memory.TOPICS["conventions"][0]
    text = path.read_text(encoding="utf-8")
    assert "\n- We always use tabs" in text
    path.write_text(text.replace("\n- We always", "\nThese rules were agreed with the whole team.\n\n- We always", 1), encoding="utf-8")
    assert auto_memory.save_facts(workspace, [auto_memory.Fact("Never commit directly to the main branch.", "conventions")])
    after = path.read_text(encoding="utf-8")
    assert "These rules were agreed with the whole team." in after
    assert "- We always use tabs for indentation." in after and "- Never commit directly to the main branch." in after
    assert after.count(f"# {auto_memory.TOPICS['conventions'][1]}\n") == 1      # the heading is not repeated


# ── file changes: a workspace that is a folder inside a repository ────────

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
                   cwd=repo, check=True, capture_output=True)


def test_changes_in_a_folder_inside_a_repository_compare_against_that_folders_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("ROOT1\nROOT2\nROOT3\n")          # same name at the top of the repository
    (sub / "a.txt").write_text("sub\n")
    (sub / "b.txt").write_text("1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    (sub / "b.txt").write_text("1\n2\n")                           # edited, not committed, before the command
    snap = filechanges.take_snapshot(sub)
    assert snap is not None
    assert snap.texts.get("b.txt") == "1\n2\n"                     # the uncommitted text is what the command started from
    (sub / "a.txt").write_text("sub\nmore\n")
    (sub / "b.txt").write_text("1\n2\n3\n")
    os.utime(sub / "a.txt", (1, 1))
    os.utime(sub / "b.txt", (1, 1))
    changes = {c.path: c for c in filechanges.changes_since(snap)}
    assert changes["a.txt"].old == "sub\n"                         # not the top-level a.txt
    assert (changes["a.txt"].added, changes["a.txt"].removed) == (1, 0)
    assert changes["b.txt"].old == "1\n2\n"
    assert (changes["b.txt"].added, changes["b.txt"].removed) == (1, 0)


# ── subagents ─────────────────────────────────────────────────────────────

def test_sync_still_lists_a_subagent_whose_task_call_was_compacted_away(workspace: Path) -> None:
    agent = make_agent(FakeProvider(scripted("report one") + scripted("report two")), workspace)
    sid = agent.session.open(None)
    run_subagent("first job", agent, subagent_type="explore", description="one")
    second = run_subagent("second job", agent, subagent_type="explore", description="two")
    assert second.startswith("[Subagent #2 Result")
    assert (agent.session.session_dir / sid / "subagents" / "1.jsonl").is_file()
    # After compaction only the second Task call is left in the conversation; the first lives on disk alone.
    agent.conversation.messages[:] = [
        {"role": "user", "content": "[summary of the earlier work]"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu2", "name": "Task",
                                           "input": {"prompt": "second job", "description": "two"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu2", "content": second}]},
    ]
    sync_subagents_for_session(agent)
    assert sorted(t.index for t in agent.subagents.all_tasks()) == [1, 2]
    assert agent.subagents.get_task("1").conversation.messages      # opened from its transcript


class _StoppedOnSecondCall(FakeProvider):
    """The user stops the subagent while its second model call is under way."""
    parent: Any = None

    def stream(self, **kw: Any):  # type: ignore[override]
        if len(self.requests) + 1 == 2:
            self.requests.append({"messages": list(kw["messages"]), "tools": kw["tools"]})
            self.parent.subagents.all_tasks()[0].stopped = True
            raise KeyboardInterrupt
        return super().stream(**kw)


def test_a_cancelled_subagents_usage_is_counted_in_the_parents_ledger(workspace: Path) -> None:
    prov = _StoppedOnSecondCall([AssistantTurn(blocks=[ToolUseBlock(id="c0", name="Ls", input={"path": "."})],
                                               stop_reason="tool_use", usage=Usage(input=1000, output=500))])
    parent = make_agent(prov, workspace)
    prov.parent = parent
    parent.session.open("sess_p")
    out = run_subagent("look", parent, subagent_type="explore", description="look")
    assert "stopped by the user" in out
    task = parent.subagents.all_tasks()[0]
    assert task.status == "cancelled" and task.input_tokens >= 1000
    assert parent.ledger.total_input_tokens == task.input_tokens       # was 0: the spend vanished from the session's cost
    assert parent.ledger.total_output_tokens == task.output_tokens
    assert parent.ledger.total_cost > 0


# ── large inputs ──────────────────────────────────────────────────────────

def test_excerpt_of_dense_text_stays_under_the_limit() -> None:
    text = "\n".join("汉字测试内容行" * 6 for _ in range(2500))       # about 0.77 tokens per character, not 0.27
    limit = 24_000
    assert large_input.estimate_tokens(text) > limit
    shown = large_input.excerpt(text, limit, Path("/tmp/full.txt"))
    assert large_input.estimate_tokens(shown) <= limit                 # was about 33,700


def test_excerpt_is_never_longer_than_the_text_it_shortens() -> None:
    text = "汉" * 3000
    assert large_input.estimate_tokens(text) > 2000
    shown = large_input.excerpt(text, 2000, Path("/tmp/full.txt"))
    assert large_input.estimate_tokens(shown) < large_input.estimate_tokens(text)
    assert shown.count("汉") < 3000                                     # head and tail no longer overlap


# ── attachments ───────────────────────────────────────────────────────────

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_attached_file_copy_is_owner_only_from_the_first_byte(workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "notes.txt"
    src.write_text("API token: abc")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(attachments.os, "chmod", lambda *a, **k: None)   # the mode must not depend on a later chmod
    old = os.umask(0o022)
    try:
        att = attachments.ingest_file(src)
    finally:
        os.umask(old)
    assert att.stored_path.read_text() == "API token: abc"
    assert att.stored_path.stat().st_mode & 0o777 == 0o600
