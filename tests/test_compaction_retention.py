"""Retention: long transcripts with planted requirements, errors, files and denials, compacted five times.

The summary model here forgets everything ("nothing to report"), so what survives was kept by code. Every fact is checked
in the stored checkpoint, in the text the model reads and, through its ref, in the transcript."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from axon.context.checkpoint import ref_text
from axon.context.messages import ACK_TEXT, exchanges
from axon.providers.base import AssistantTurn, TextBlock, ToolResultBlock, ToolUseBlock, Usage
from axon.session.store import iter_records
from tests.fakes import FakeProvider
from tests.test_core_helpers import make_agent

ROUNDS = 5
DENIED = "User declined this action. Their reason: never deploy on a Friday"


class Forgetful(FakeProvider):
    """A summary model that writes nothing useful."""

    def stream(self, **kw: Any):  # type: ignore[override]
        self.requests.append(kw)
        self._last = AssistantTurn(blocks=[TextBlock(text="nothing to report")], usage=Usage(input=10, output=3))
        return iter(())


class OpenAIForgetful(Forgetful):
    def encode_tool_results(self, results: list[ToolResultBlock]) -> list[dict[str, Any]]:
        return [{"role": "tool", "tool_call_id": r.tool_use_id, "content": f"Error: {r.content}" if r.is_error else r.content} for r in results]


class Script:
    """Writes the same steps to the conversation and to the transcript, as the agent loop does."""

    def __init__(self, workspace: Path, openai: bool) -> None:
        self.workspace, self.openai, self.n = workspace, openai, 0
        self.agent = self._new()

    def _new(self) -> Any:
        provider = OpenAIForgetful() if self.openai else Forgetful()
        return make_agent(provider, self.workspace, context_limit=60_000, repo_map=False, compact_background=False)

    def resume(self) -> None:
        sid = self.agent.session.active_session_id
        todos = self.agent.todos.items
        self.agent = self._new()
        self.agent.conversation = self.agent.session.load(sid)
        assert [t.content for t in self.agent.todos.items] == [t.content for t in todos]

    def user(self, text: str) -> None:
        self.agent.conversation.append_user(text)
        self.agent.session.append_user(text)

    def say(self, text: str) -> None:
        turn = AssistantTurn(blocks=[TextBlock(text=text)])
        self.agent.conversation.append_assistant(turn)
        self.agent.session.append_turn(turn)

    def tool(self, name: str, args: dict[str, Any], result: str, bad: bool = False) -> str:
        self.n += 1
        tid = f"call_{self.n}"
        turn = AssistantTurn(blocks=[ToolUseBlock(id=tid, name=name, input=args)], stop_reason="tool_use")
        if self.openai:
            turn.native = {"role": "assistant", "content": None, "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        self.agent.conversation.append_assistant(turn)
        self.agent.session.append_turn(turn)
        block = [ToolResultBlock(tool_use_id=tid, content=result, is_error=bad)]
        self.agent.conversation.append_tool_results(block, provider_encoder=self.agent.provider.encode_tool_results)
        self.agent.session.append_results(block)
        return tid


def _log(verdict: str) -> str:
    noise = "\n".join(f"tests/test_{i}.py::test_ok PASSED" for i in range(500))
    return f"Command exited with non-zero code 1.\nOutput:\n{noise}\n{verdict}"


def _round(s: Script, shape: str, n: int, planted: dict[str, list[Any]]) -> None:
    """One stretch of work, long enough that a compaction is worth it, with one fact of each kind planted in it."""
    if n == 0 or shape == "many turns" or (shape == "mixed" and n % 2):
        rule = f"Step {n}: Do NOT touch schema_{n}.sql, and keep the name value_{n}\nexactly as it is."
        s.user(rule)
        planted["rules"].append(rule)
    verdict = f"E   AssertionError: expected {n}7 rows, got {n}3 (rows.py:{n}21)"
    s.tool("Bash", {"command": f"pytest tests/part_{n}.py"}, _log(verdict))
    planted["errors"].append(verdict)
    s.tool("Bash", {"command": f"deploy --stage {n}"}, DENIED, bad=True)
    planted["denied"].append(f"deploy --stage {n}")
    s.tool("Read", {"path": str(s.workspace / f"src/read_{n}.py")}, "source line\n" * 1500)
    planted["read"].append(f"src/read_{n}.py")
    for k in range(3):
        s.tool("Write", {"path": f"src/edit_{n}_{k}.py", "content": "body = 1\n" * 1500}, "Successfully wrote the file.")
        planted["edited"].append(f"src/edit_{n}_{k}.py")
    s.tool("Edit", {"path": f"src/broken_{n}.py", "old_string": "a", "new_string": "b"}, "old_string was not found", bad=True)
    s.tool("Edit", {"path": f"src/broken_{n}.py", "old_string": "c", "new_string": "b"}, "Edited.")       # resolved: no longer open
    if shape != "one long turn":
        s.say(f"step {n} finished")
        s.user("continue")


def _paired(messages: list[dict[str, Any]]) -> bool:
    calls = {e.id: e for e in exchanges(messages)}
    answers = [m["tool_call_id"] for m in messages if m.get("role") == "tool"]
    answers += [b["tool_use_id"] for m in messages if isinstance(m.get("content"), list) for b in m["content"] if b.get("type") == "tool_result"]
    return len(answers) == len(calls) and all(a in calls for a in answers) and all(e.result is not None for e in calls.values())


@pytest.mark.parametrize("resumed", [False, True], ids=["live", "resumed"])
@pytest.mark.parametrize("openai", [False, True], ids=["blocks", "tool-messages"])
@pytest.mark.parametrize("shape", ["one long turn", "many turns", "mixed"])
def test_every_planted_fact_survives_five_compactions(workspace: Path, shape: str, openai: bool, resumed: bool) -> None:
    s = Script(workspace, openai)
    s.agent.todos.replace([{"content": "migrate the reader", "status": "in_progress"}, {"content": "write the docs", "status": "pending"}])
    s.agent.permissions.add_session_rule("allow", "Bash(git status)")
    s.agent.goal = "all parts green"
    s.user("Open the staging page first.")
    s.tool("BrowserNavigate", {"url": "https://staging.example.test/orders", "tab_id": 7}, "Opened the page.")
    pinned = s.tool("Bash", {"command": "cat limits.txt"}, "PINNED LIMIT 4711 rows")
    s.agent.context.pins[pinned] = {"label": "the limits", "tokens": 6}
    planted: dict[str, list[Any]] = {k: [] for k in ("rules", "errors", "denied", "read", "edited")}
    for n in range(ROUNDS):
        _round(s, shape, n, planted)
        before = s.agent.conversation.token_estimate()
        assert s.agent.compact(trigger="auto") is True
        assert before - s.agent.conversation.token_estimate() >= 0.1 * s.agent.context.threshold()
        assert _paired(s.agent.conversation.messages)
        if resumed:
            s.resume()
    messages = s.agent.conversation.messages
    ckpt = s.agent.conversation.checkpoint
    assert ckpt["n"] == ROUNDS
    text = messages[0]["content"]
    everything = json.dumps(messages, ensure_ascii=False)

    # requirements: each one word for word, either still a message or in the checkpoint and its text
    typed = [m["content"] for m in messages[1:] if m["role"] == "user" and isinstance(m["content"], str)]
    kept = [c["text"] for c in ckpt["constraints"]]
    for rule in planted["rules"]:
        assert rule in typed or (rule in kept and rule in text), rule
    assert len(kept) == len(set(kept) - {"continue"}) + kept.count("continue")       # merged, not repeated

    calls = [e for e in exchanges(messages)]
    visible = json.dumps([e.input for e in calls])
    files = {f["path"]: f for f in ckpt["files"]}
    for path in planted["edited"]:
        assert files.get(path, {}).get("edited") or path in visible, path
        assert path in everything
    for path in planted["read"]:
        assert files.get(path, {}).get("read") or path in visible, path
    for verdict in planted["errors"]:                       # it was the last line of a 16,000-character log
        assert any(e["text"].endswith(verdict) for e in ckpt["errors"]) or verdict in str([e.result for e in calls]), verdict
        assert verdict in everything
    assert not any(e["target"].startswith("src/broken_") for e in ckpt["errors"])
    for command in planted["denied"]:
        assert any(d["target"] == command and d["reason"] == DENIED for d in ckpt["denials"]) or command in visible, command
        assert command in text or command in visible
    exits = {c["command"]: c["exit"] for c in ckpt["commands"]}
    assert exits["pytest tests/part_0.py"] == 1 and "deploy --stage 0" not in exits        # a declined command never ran
    assert [t["content"] for t in ckpt["todos"]] == ["migrate the reader", "write the docs"]
    assert "[>] migrate the reader" in text and "[ ] write the docs" in text
    assert ckpt["browser"]["url"] == "https://staging.example.test/orders" and ckpt["browser"]["tab"] == 7
    assert "https://staging.example.test/orders" in text
    assert text.count("PINNED LIMIT 4711 rows") >= 1        # a pinned result stays whole, also after a resume
    if not resumed:                                         # goal and session rules belong to the live agent
        assert ckpt["goal"] == "all parts green" and ckpt["permissions"]["rules"] == ["allow Bash(git status)"]
        assert "allow Bash(git status)" in text
        assert ckpt["pins"] == [{"id": pinned, "label": "the limits"}]
    assert text.count(ACK_TEXT) == 0 and text.count("[Summary of the earlier conversation") == 1

    # every ref leads to the record that holds the fact
    records = list(iter_records(s.agent.session.active_file))
    for c in ckpt["constraints"]:
        assert records[c["ref"]["record"] - 1]["data"]["content"] == c["text"], ref_text(c["ref"])
    for item in [*ckpt["errors"], *ckpt["denials"], *ckpt["commands"], *files.values()]:
        ref = item["ref"]
        found = records[ref["record"] - 1]["data"][ref["item"] - 1]
        assert found["tool_use_id"] == ref["tool_use_id"] and ref["session"] == s.agent.session.active_session_id


def test_decisions_are_merged_not_rewritten(workspace: Path) -> None:
    s = Script(workspace, False)
    planted: dict[str, list[Any]] = {k: [] for k in ("rules", "errors", "denied", "read", "edited")}
    answers = ["## Decisions\n- Use WAL mode.\n- Retry twice.\n\n## Narrative\nfirst part", "## Decisions\n- retry twice.\n- Drop the cache.\n## Narrative\nsecond part"]
    s.agent.context.generate_summary = lambda *a, **k: (answers.pop(0), None)
    for n in range(2):
        _round(s, "one long turn", n, planted)
        assert s.agent.compact(trigger="auto")
    ckpt = s.agent.conversation.checkpoint
    assert ckpt["decisions"] == ["Use WAL mode.", "retry twice.", "Drop the cache."] and ckpt["narrative"] == "second part"
