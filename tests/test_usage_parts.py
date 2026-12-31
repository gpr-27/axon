"""/usage: who used what in a chat, read from its files; and where the prices in a list of models come from."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest
from fakes import FakeProvider
from test_core_helpers import make_agent
from test_keyboard_menus import axon_home  # noqa: F401  (fixture: isolated AXON_HOME)

from axon import storage
from axon.commands import usage_screen as us
from axon.providers import pricing
from axon.ui.theme import display_width, strip_ansi


def _turn(cost_in: int, tools: list[tuple[str, dict]] = (), seconds: float = 2.0, model: str = "gemini-3.5-flash-lite") -> dict:
    return {"type": "assistant_turn", "data": {
        "model": model, "duration_s": seconds, "usage": {"input": cost_in, "output": 100, "cache_read": 0, "cache_write": 0},
        "tool_uses": [{"id": f"c{i}{cost_in}", "name": n, "input": inp} for i, (n, inp) in enumerate(tools)],
        "call": {"provider": "Google Gemini"}}}


@pytest.fixture
def chat(workspace, axon_home):  # noqa: F811
    a = make_agent(FakeProvider([]), workspace)
    sid = a.session.active_session_id
    main = a.session._file(sid)
    sub = main.parent / "subagents"
    sub.mkdir(parents=True, exist_ok=True)

    def write(path, *records):
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    write(main, _turn(1_000_000, [("Task", {}), ("Task", {})]))
    write(sub / "1.jsonl", _turn(2_000_000, [("Read", {}), ("Write", {"path": "a.py", "content": "1\n2\n"}), ("Write", {"path": "b.py", "content": "x\n"})]),
          {"type": "tool_results", "data": [{"tool_use_id": "c22000000", "content": "no", "is_error": True}]})
    write(sub / "2.jsonl", _turn(3_000_000, [("Read", {})]), _turn(10, model="nobody-knows"))
    (sub / "agent-sub-1.meta.json").write_text(json.dumps({"title": "Explore the ui", "status": "completed"}))
    (sub / "agent-sub-2.meta.json").write_text(json.dumps({"title": "Explore the mcp", "status": "running"}))
    for source, session in (("main", sid), ("title", sid), ("explore", sid + "_sub_1"), ("title", "another-chat")):
        storage.append_jsonl(storage.user_file("usage.jsonl"), {"session": session, "source": source, "model": "gemini-3.5-flash-lite",
                                                                "usage": {"input": 1000, "output": 0}, "cost": 0.0003})
    return a


def test_every_part_of_a_chat_has_its_own_row_and_they_add_up(chat) -> None:
    su = us.session_usage(chat)
    assert [(p.name, p.kind, len(p.calls), p.tools.total()) for p in su.parts] == [
        ("Main chat", "main", 1, 2), ("1 Explore the ui", "subagent", 1, 3), ("2 Explore the mcp", "subagent", 2, 1), ("Chat title", "beside", 1, 0)]
    assert su.calls == 5 and su.total_cost == sum((p.cost for p in su.parts), Decimal(0))
    assert su.parts[0].cost == Decimal("0.30025") and su.parts[1].cost == Decimal("0.60025")
    assert su.api_s == 8.0 and (su.added, su.edited_files) == (2, 1)            # a subagent's edit counts, a failed one does not
    text = strip_ansi("\n".join(us.usage_lines(chat, 120)))
    assert "1 Explore the ui" in text and "running" in text and "of it subagents" in text and "n/a (no timed call" not in text
    assert [r.split() for r in text.splitlines() if r.split()[:1] == ["Read"]] == [["Read", "-", "2", "2"]]


@pytest.mark.parametrize("width", [40, 60, 80, 100, 160])
def test_the_breakdown_fits_and_keeps_the_names_and_costs(chat, width) -> None:
    rows = us.part_lines(us.session_usage(chat), width)
    assert all(display_width(r) <= width for r in rows)
    text = strip_ansi("\n".join(rows))
    assert "$0.600" in text and ("1 Explore the ui" in text or width < 60)


def test_prices_come_from_the_user_then_the_provider_then_the_catalog(monkeypatch, axon_home) -> None:  # noqa: F811
    from axon.providers import registry
    monkeypatch.setattr(pricing, "_listed", {})
    monkeypatch.setattr(pricing, "_catalog", {"openrouter": {"org/new": {"input": 9.0, "output": 9.0, "cache_write": 0.0},
                                                             "org/quiet": {"input": 1.0, "output": 2.0, "cache_write": 0.0}}})
    pricing.record_listed("openrouter", [{"id": "org/New", "pricing": {"prompt": "0.0000003", "completion": "0.0000025", "input_cache_read": "0.00000003"}},
                                         {"id": "org/auto", "pricing": {"prompt": "-1", "completion": "-1"}}, {"id": "org/quiet"}, "junk"])
    assert pricing.price_hint("org/new", "openrouter") == "$0.30 in · $2.50 out /1M · $0.03 cached"
    assert pricing.price_hint("org/quiet", "openrouter") == "$1.00 in · $2.00 out /1M"
    assert pricing.price_hint("org/auto", "openrouter") == "" and pricing.price_hint("llama3.1:8b", "ollama") == "free"
    registry.apply_user_pricing({"openrouter": {"org/new": {"input": 5, "output": 6}}})
    try:
        assert pricing.price_hint("org/new", "openrouter") == "$5.00 in · $6.00 out /1M"
    finally:
        registry.apply_user_pricing({})


def test_the_saved_catalog_is_used_and_a_damaged_one_ignored(monkeypatch, axon_home) -> None:  # noqa: F811
    storage.cache_dir()
    for text, want in (('{"groq": {"m-9": {"input": 0.5, "output": 1.0}}}', "$0.50 in · $1.00 out /1M"), ("{broken", ""), ("[]", "")):
        pricing._catalog_file().write_text(text)
        monkeypatch.setattr(pricing, "_catalog", None)
        assert pricing.price_hint("m-9", "groq") == want


@pytest.mark.parametrize("request_, wants", [
    ("test 5 tool calls, but one after another: one tool call, then the result", True),
    ('But after every tool call, you have to mention, "Yes, this tool call has worked."', True),
    ("Say something between the tool calls", True), ("Print a line after each step", True),
    ("fix the bug in parser.py and run the tests", False), ("What all can you do?", False), ("rename all the files", False)])
def test_words_between_calls_are_asked_for_only_when_the_user_wants_them(request_, wants) -> None:
    from axon.agent import follow_up
    assert bool(follow_up.speak_between(request_, True)) is wants
    assert follow_up.speak_between(request_, True) != follow_up.speak_between(request_, False) or not wants


def test_the_reminder_goes_with_every_request_and_stays_out_of_the_chat(workspace, axon_home) -> None:  # noqa: F811
    from fakes import scripted
    seen: list[str] = []

    class Spy(FakeProvider):
        def stream(self, *a, **k):
            seen.append(str(a) + str(k))
            return super().stream(*a, **k)
    a = make_agent(Spy(scripted(("Ls", {}), "done")), workspace)
    a.run_turn("After every tool call say yes.")
    assert len(seen) == 2 and all("between the tool calls" in s for s in seen)
    assert "between the tool calls" not in str(a.conversation.messages)
