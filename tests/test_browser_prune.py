"""A browser chat must not re-send every old page read and screenshot on every model call."""
from axon.agent.context import OBSERVATION_STUB, prune_observations
from axon.agent.state import Conversation
from axon.features import browser_bridge as bb


def _call(i, name):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}]}


def _res(i, text, images=False):
    m = {"role": "tool", "tool_call_id": f"c{i}", "content": text}
    if images:
        m["images"] = [{"path": f"/x/{i}.jpg", "mime": "image/jpeg"}]
    return m


def _conv():
    c = Conversation()
    # turn 1: a big read and a screenshot, then a short click
    c.messages += [{"role": "user", "content": "fill the form\n\n[Axon in Chrome observed the tab: " + "F" * 5000 + "]"},
                   _call(1, "BrowserRead"), _res(1, "FIELD " * 2000),
                   _call(2, "BrowserScreenshot"), _res(2, "Screenshot 1024x700", images=True),
                   _call(3, "BrowserClick"), _res(3, "clicked e5"),
                   {"role": "assistant", "content": "done"},
                   # turn 2: three reads and two screenshots
                   {"role": "user", "content": "now the next page"},
                   _call(4, "BrowserRead"), _res(4, "A" * 3000),
                   _call(5, "BrowserRead"), _res(5, "B" * 3000, images=True),
                   _call(6, "BrowserRead"), _res(6, "C" * 3000),
                   _call(7, "BrowserScreenshot"), _res(7, "Screenshot", images=True)]
    return c


def test_old_turns_shrink_and_current_turn_keeps_newest():
    c = _conv()
    cut = prune_observations(c)
    by = {m.get("tool_call_id"): m for m in c.messages if m.get("role") == "tool"}
    assert cut > 0
    assert by["c1"]["content"] == OBSERVATION_STUB.format(tool="BrowserRead")      # old big read -> stub
    assert "images" not in by["c2"]                                                   # old screenshot picture gone
    assert by["c3"]["content"] == "clicked e5"                                        # short action lines survive
    assert by["c4"]["content"].startswith("[Earlier BrowserRead")                     # 3rd-newest read in this turn
    assert by["c5"]["content"] == "B" * 3000 and by["c6"]["content"] == "C" * 3000   # two newest reads whole
    assert "images" in by["c7"] and "images" not in by["c5"]                          # one screenshot picture only: the newest
    assert "F" * 100 not in c.messages[0]["content"] and "observation removed" in c.messages[0]["content"]


def test_pairing_and_current_prompt_are_untouched_and_it_is_idempotent():
    c = _conv()
    prune_observations(c)
    before = [dict(m) for m in c.messages]
    assert prune_observations(c) == 0 and c.messages == before                        # stable prefix: caches keep working
    assert [m["tool_call_id"] for m in c.messages if m.get("role") == "tool"] == [f"c{i}" for i in range(1, 8)]
    assert c.messages[8]["content"] == "now the next page"


def test_pinned_results_are_kept():
    c = _conv()
    prune_observations(c, pins={"c1"})
    assert c.messages[2]["content"].startswith("FIELD")


def test_anthropic_style_tool_result_blocks_are_pruned_too():
    c = Conversation()
    c.messages += [{"role": "user", "content": "go"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "BrowserRead", "input": {}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "X" * 4000}]},
                   {"role": "assistant", "content": "ok"},
                   {"role": "user", "content": "next"}]
    prune_observations(c)
    assert c.messages[2]["content"][0]["content"] == OBSERVATION_STUB.format(tool="BrowserRead")


def test_non_browser_results_are_left_alone():
    c = Conversation()
    c.messages += [{"role": "user", "content": "go"}, _call(1, "Task"), _res(1, "Z" * 5000),
                   {"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}]
    assert prune_observations(c) == 0


def test_panel_sessions_turn_pruning_and_early_compaction_on():
    o = bb.panel_defaults().settings_overrides
    assert o["prune_observations"] is True and o["context_limit"] <= 64_000 and o["compact_at"] <= 0.6


def test_read_caps_hold_whatever_the_model_asks():
    text = "h1\nh2\nh3\nh4\nh5\n" + "\n".join(f"e{i} | x" for i in range(2000))
    assert len(bb.bound_read(text, {"mode": "fields", "max_lines": 10**9}).splitlines()) <= bb.MAX_READ_LINES + 6
    assert len(bb.bound_read("w " * 100_000, {"mode": "text", "max_chars": 10**9})) <= bb.MAX_READ_CHARS + 200
    assert bb.bound_read("hello", {"mode": "text", "max_chars": "garbage"}) == "hello"


def test_screenshots_are_small_by_default():
    sent = {}

    class _B:
        def call(self, action, params, **kw):
            sent.update(params)
            return '{"data_url":"data:image/jpeg;base64,AAAA","width":1024,"height":700,"mime":"image/jpeg","url":"u"}'

    import pytest
    from unittest import mock
    with mock.patch.object(bb, "get_bridge", lambda: _B()), mock.patch.object(bb, "_save_shot", lambda r: ("/p.jpg", {"width": 1, "height": 1})):
        bb.BrowserScreenshotTool().run({}, type("C", (), {"images": [], "agent": None})())
    assert sent["format"] == "jpeg" and sent["max_width"] <= 1024
