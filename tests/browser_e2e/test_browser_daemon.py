"""Panel chats as daemon sessions: the turn goes on without its panel, and a panel that comes back follows it."""
from __future__ import annotations

import browser_harness as bh

from axon.providers.base import AssistantTurn, TextBlock, ToolUseBlock


def test_a_reopened_panel_follows_the_turn_and_answers_its_approval(world, tmp_path):
    from axon.runtime.daemon import DaemonServer
    daemon = DaemonServer(0, tmp_path / "ws")
    world.server.daemon = daemon
    world.model._turns = [
        AssistantTurn(blocks=[ToolUseBlock(id="t1", name="WebFetch", input={"url": "http://127.0.0.1:9/x", "prompt": "read"})],
                      stop_reason="tool_use"),
        AssistantTurn(blocks=[TextBlock(text="finished after the reload")], stop_reason="end_turn"),
    ]
    try:
        world.allow()
        tab = world.tab("/")
        panel = world.panel(tab)
        panel.send("fetch it")
        assert "WebFetch" in panel.wait_card()
        panel.close()
        chat = next(iter(world.server.chats.values()))
        assert chat.busy and chat.asks_state()["pending"]                 # closing the panel stopped nothing
        assert daemon.runtime(chat.session_id, create=False) is chat      # the page and a phone see the same request
        panel = world.panel(tab)
        assert "WebFetch" in panel.wait_card()
        panel.press("Allow")
        bh.wait_for(lambda: "finished after the reload" in panel.steps(), 30, "the answer in the reopened panel")
        assert panel.steps().count("fetch it") == 1
        bh.wait_for(lambda: not chat.busy, 10, "the turn to end")
    finally:
        daemon.shutdown_runs()
        daemon.server_close()


def test_this_time_allows_one_action_and_is_not_saved(world):
    panel = world.panel(world.tab("/"))
    for _ in range(2):                                     # the second read asks again
        call = world.call("read", panel=panel)
        assert "What may it do" in panel.wait_card()
        panel.press("This time")
        assert not call.done().err and call.ok
    assert not world.ext("chrome.storage.local.get('siteLevels').then((v) => Object.keys(v.siteLevels || {}).length)")
