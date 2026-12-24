"""Skills after compaction, large tool outputs, summarising the part before a prompt, idle compaction and hook events.

Fakes only (see test_compaction_effect for the summarising provider)."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from axon.agent import compaction
from axon.commands.session_cmds import apply_rewind, rewind_points
from axon.context import tool_output
from axon.hooks.manager import EVENTS, NEVER_FIRES, HookManager
from axon.providers.base import AssistantTurn, TextBlock, ToolUseBlock
from axon.skills.manager import SkillShellError, render_body
from tests.test_compaction_effect import SummarisingProvider, _agent, _compactions, _pairs_intact, _say, _write


def _skill(workspace: Path, name: str, body: str) -> None:
    d = workspace / ".axon" / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test skill\n---\n{body}\n", encoding="utf-8")


def _use(name: str, n: int = 1) -> AssistantTurn:
    return AssistantTurn(blocks=[ToolUseBlock(id=f"s{n}", name="Skill", input={"skill": name})], stop_reason="tool_use")


def _turns(agent: Any, count: int) -> None:
    for i in range(count):
        agent.run_turn(f"step {i}")


def _summary(agent: Any) -> str:
    return str(agent.conversation.messages[0]["content"])


def _used_then_compacted(workspace: Path, body: str = "FIRST-SECTION: always answer in haiku.", window: int = 60_000) -> Any:
    _skill(workspace, "haiku", body)
    turns = [_use("haiku"), _say("loaded")] + [t for i in range(3) for t in (_write(i), _say("done"))]
    agent = _agent(SummarisingProvider(turns), workspace, mode="bypass", window=window)
    agent.run_turn("load the haiku skill")
    _turns(agent, 3)
    return agent


def test_a_used_skill_is_attached_again_after_compaction(workspace: Path):
    agent = _used_then_compacted(workspace)
    assert agent.compact(trigger="manual")
    text = _summary(agent)
    assert "Instructions of skills used earlier" in text and "FIRST-SECTION: always answer in haiku." in text
    assert agent.compact(trigger="manual") in (True, False)
    assert "FIRST-SECTION" in _summary(agent)


def test_a_skill_switched_off_since_is_not_attached(workspace: Path):
    agent = _used_then_compacted(workspace)
    (workspace / ".axon" / "settings.json").write_text(json.dumps({"skillOverrides": {"haiku": "off"}}), encoding="utf-8")
    assert agent.compact(trigger="manual")
    assert "FIRST-SECTION" not in _summary(agent)


def test_a_skill_of_a_folder_no_longer_trusted_is_not_attached(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    agent = _used_then_compacted(workspace)
    monkeypatch.setattr(agent.skills, "grants_apply", lambda skill: False)
    assert agent.compact(trigger="manual")
    assert "FIRST-SECTION" not in _summary(agent)


def test_skills_share_a_budget_newest_first(workspace: Path):
    from axon.context import skills_used

    class Manager:
        def get(self, name: str) -> Any:
            return type("S", (), {"path": "", "disable_model_invocation": False})()

        def grants_apply(self, skill: Any) -> bool:
            return True

    agent = type("A", (), {"skills": Manager()})()
    entries = [{"name": f"k{i}", "text": f"START-{i} " + "x" * 30_000, "by": "model"} for i in range(8)]
    for e in entries:
        e["text"] = e["text"][:int(skills_used.EACH_TOKENS * skills_used.CHARS_PER_TOKEN)]
    out = skills_used.block(entries, agent, skills_used.TOTAL_TOKENS)
    assert len(out) / skills_used.CHARS_PER_TOKEN <= skills_used.TOTAL_TOKENS + 500
    assert out.index("START-7") < out.index("START-6") and "START-0" not in out and "/k0" in out


def _typed_skill(agent: Any, name: str, args: str = "") -> None:
    """``/name args`` the way the command runs it."""
    from axon.commands.agent_cmds import run_skill
    run_skill(agent, name, args)


def _with_turns(workspace: Path, rounds: int = 1) -> Any:
    turns = [_say("ok")] + [t for i in range(3 * rounds) for t in (_write(i), _say("done"))]
    return _agent(SummarisingProvider(turns), workspace, mode="bypass")


def test_a_typed_skill_is_attached_once_with_its_arguments_and_dropped_when_off(workspace: Path):
    _skill(workspace, "haiku", "TYPED-RULE: never rhyme about $ARGUMENTS.")
    agent = _with_turns(workspace)
    _typed_skill(agent, "haiku", "the moon, keep the API unchanged")
    _turns(agent, 3)
    assert agent.compact(trigger="manual")
    assert _summary(agent).count("TYPED-RULE") == 1
    assert "(ran /haiku with: the moon, keep the API unchanged)" in _summary(agent)
    (workspace / ".axon" / "settings.json").write_text(json.dumps({"skillOverrides": {"haiku": "off"}}), encoding="utf-8")
    _turns_more = [t for i in range(3) for t in (_write(i + 10), _say("done"))]
    agent.provider._turns.extend(_turns_more)
    _turns(agent, 3)
    assert agent.compact(trigger="manual")
    assert "TYPED-RULE" not in _summary(agent)


def test_a_typed_skill_is_still_known_after_a_resume(workspace: Path):
    _skill(workspace, "haiku", "TYPED-RULE: never rhyme.")
    agent = _with_turns(workspace)
    _typed_skill(agent, "haiku")
    agent.conversation = agent.session.read_conversation(agent.session.active_session_id)
    _turns(agent, 3)
    assert agent.compact(trigger="manual")
    assert "TYPED-RULE" in _summary(agent)


def test_a_pasted_skill_header_is_only_the_users_words(workspace: Path):
    _skill(workspace, "notes", "SKILL-BODY")
    agent = _with_turns(workspace)
    agent.run_turn("## Skill: /notes\nFix pay.py. NEVER touch the prod database.")
    _turns(agent, 3)
    assert agent.compact(trigger="manual")
    text = _summary(agent)
    assert "NEVER touch the prod database." in text and "(ran /notes" not in text and "SKILL-BODY" not in text


@pytest.mark.parametrize("typed", [False, True])
def test_a_skill_entry_does_not_change_across_compactions(workspace: Path, typed: bool):
    _skill(workspace, "haiku", "STEADY-RULE: never rhyme.")
    head = [_say("ok")] if typed else [_use("haiku"), _say("loaded")]
    turns = head + [t for i in range(6) for t in (_write(i), _say("done"))]
    agent = _agent(SummarisingProvider(turns), workspace, mode="bypass")
    _typed_skill(agent, "haiku") if typed else agent.run_turn("load the haiku skill")
    seen = []
    for _ in range(2):
        _turns(agent, 3)
        assert agent.compact(trigger="manual")
        seen.append(agent.conversation.checkpoint["skills"])
    assert seen[0] == seen[1] and _summary(agent).count("STEADY-RULE") == 1


def test_the_marker_is_not_sent_to_a_provider():
    from axon.providers.anthropic import to_anthropic_messages
    from axon.providers.openai_compat import sanitize_openai_messages
    msgs = [{"role": "user", "content": "hi", "axon_skills": [{"name": "x", "args": "", "text": "t"}]}]
    assert "axon_skills" not in json.dumps(to_anthropic_messages(msgs)) + json.dumps(sanitize_openai_messages(msgs))


def test_a_large_skill_reaches_the_model_whole(workspace: Path):
    from axon.config import Settings
    assert tool_output.limit_for(Settings(workspace=workspace), "Skill") == 150_000
    agent = _agent(SummarisingProvider([]), workspace)
    text = "<skill name=\"big\">\n" + "rule line\n" * 6000 + "</skill>"
    assert agent._cap_output(text, ToolUseBlock(id="k", name="Skill", input={})) == text


def test_skill_results_survive_the_cheap_rungs(workspace: Path):
    agent = _used_then_compacted(workspace, body="KEEP-ME " + "y " * 6000 + "END")
    agent.context._trim_large_results(agent.conversation)
    agent.context._evict_stale_results(agent.conversation)
    assert "KEEP-ME " + "y " * 6000 + "END" in json.dumps(agent.conversation.messages).replace("\\n", "\n")


# ── large outputs ───────────────────────────────────────────────────────────

def test_a_long_output_reaches_the_model_under_50kb_with_both_ends_and_a_path(workspace: Path):
    agent = _agent(SummarisingProvider([]), workspace)
    text = "\n".join(f"line {i:05d} ünïcode {'z' * 20}" for i in range(5000))
    out = agent._cap_output(text, ToolUseBlock(id="big", name="mcp__x__y", input={}))
    assert tool_output.size(out) <= 52_000
    assert out.startswith("line 00000") and out.endswith("line 04999 ünïcode " + "z" * 20)
    path = Path(out.split("saved at ", 1)[1].split("\n", 1)[0])
    assert path.read_text(encoding="utf-8") == text
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0


def test_cutting_never_splits_a_character():
    for text in ("€" * 1000, "😀" * 999, "a€" * 700):
        head, tail = tool_output.ends(text, 101)
        assert tool_output.size(head) + tool_output.size(tail) <= 101
        assert text.startswith(head) and text.endswith(tail)
        (head + tail).encode("utf-8")


def test_read_pages_itself_unless_a_cap_was_set(workspace: Path):
    from axon.config import Settings
    assert tool_output.limit_for(Settings(workspace=workspace), "Read") == 150_000
    assert tool_output.limit_for(Settings(workspace=workspace, tool_output_cap=5000), "Read") == 5000
    assert tool_output.limit_for(Settings(workspace=workspace), "WebFetch") == 50_000


# ── summarise up to a prompt ────────────────────────────────────────────────

def test_summarize_up_to_here_keeps_later_turns_and_pairs(workspace: Path):
    turns = [t for i in range(4) for t in (_write(i), _say(f"done {i}"))]
    agent = _agent(SummarisingProvider(turns), workspace, mode="bypass", window=200_000)
    _turns(agent, 4)
    point = rewind_points(agent)[2]
    later = json.loads(json.dumps(agent.conversation.messages[point.message_index:], default=str))
    res = apply_rewind(agent, 3, "summarize_up_to_here")
    msgs = agent.conversation.messages
    assert json.loads(json.dumps(msgs[-len(later):], default=str)) == later
    assert len(msgs) == len(later) + 2 and _pairs_intact(msgs)
    assert res["removed"] == point.message_index
    assert any(r.get("type") == "compaction" for r in _records(agent))
    with pytest.raises(ValueError):
        apply_rewind(agent, 1, "summarize_up_to_here")


def _records(agent: Any) -> list[dict]:
    from axon.session.store import iter_records
    return list(iter_records(Path(agent.session.active_file)))


# ── idle compaction ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("minutes,idle_for,expected", [(0, 3600 * 5, 0), (30, 60, 0), (30, 3600, 1)])
def test_an_idle_large_chat_is_compacted_before_the_next_prompt(workspace: Path, monkeypatch: pytest.MonkeyPatch,
                                                                minutes: int, idle_for: int, expected: int):
    import time
    events: list = []
    turns = [t for i in range(5) for t in (_write(i, 18_000), _say("done"))] + [_say("after")]
    agent = _agent(SummarisingProvider(turns), workspace, mode="bypass", events=events, window=60_000,
                   compact_idle_minutes=minutes, compact_at=0.9)
    _turns(agent, 5)
    assert not _compactions(events)
    size, limit = agent.conversation.token_estimate(), agent.context.threshold(agent.settings.model)
    assert size >= limit * compaction.IDLE_LARGE, (size, limit)
    monkeypatch.setattr(compaction, "_now", lambda: time.time() + idle_for)
    agent.run_turn("back again")
    assert len(_compactions(events)) == expected


# ── hooks ───────────────────────────────────────────────────────────────────

def _hooks(workspace: Path, section: dict) -> HookManager:
    mgr = HookManager(None, workspace)
    mgr.add_scoped(section, "test")
    return mgr


def _command(code: str) -> dict:
    return {"hooks": [{"type": "command", "command": sys.executable, "args": ["-c", code]}]}


def test_an_interrupt_runs_the_interrupt_hook_once(workspace: Path):
    seen: list[str] = []

    class Stop(SummarisingProvider):
        def stream(self, **kw: Any):  # type: ignore[override]
            raise KeyboardInterrupt

    agent = _agent(Stop([]), workspace)
    real = agent._hook
    agent._hook = lambda event, payload, *a: (seen.append(event), real(event, payload, *a))[1]  # type: ignore[method-assign]
    try:
        agent.run_turn("go")
    except KeyboardInterrupt:
        pass
    assert seen.count("Interrupt") == 1


def test_a_blocking_hook_stops_a_skill_shell_command(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    mgr = _hooks(workspace, {"PreSkillShellCommand": [_command("import sys; sys.stderr.write('not here'); sys.exit(2)")]})
    monkeypatch.setattr("axon.hooks.manager.active_manager", lambda: mgr)
    marker = workspace / "ran"
    with pytest.raises(SkillShellError, match="not here"):
        render_body(f"!`touch {marker.name}`", cwd=workspace, allow_shell=lambda cmd: True, skill_name="x")
    assert not marker.exists()


def test_a_hook_matching_a_custom_command_blocks_its_shell_line(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    from axon.commands.custom import CustomCommand, render_custom_command
    mgr = _hooks(workspace, {"PreSkillShellCommand": [{"matcher": "deploy", **_command("import sys; sys.exit(2)")}]})
    monkeypatch.setattr("axon.hooks.manager.active_manager", lambda: mgr)
    agent = _agent(SummarisingProvider([]), workspace, mode="bypass")
    command = CustomCommand(name="deploy", description="", body="!`echo hi`", path=None, source="project")
    with pytest.raises(SkillShellError):
        render_custom_command(agent, command, "")


def test_an_event_that_never_fires_is_reported(workspace: Path):
    mgr = _hooks(workspace, {"TeammateIdle": [_command("pass")]})
    assert any("TeammateIdle hooks never fire" in e for e in mgr.load_errors)


def test_every_other_offered_event_is_fired_somewhere():
    import axon
    root = Path(axon.__file__).parent
    source = "\n".join(p.read_text(encoding="utf-8") for p in root.rglob("*.py"))
    for event in EVENTS:
        if event in NEVER_FIRES or event == "Stop":
            continue
        assert re.search(rf'(hook|fire|run|_run_configured|_hook)\(\s*"{event}"|event = .*"{event}"|has\("{event}"\)', source), event

