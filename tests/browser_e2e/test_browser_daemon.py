"""Panel chats as daemon sessions: the turn goes on without its panel, and a panel that comes back follows it."""
from __future__ import annotations

import browser_harness as bh

from axon.providers.base import AssistantTurn, TextBlock, ToolUseBlock


def test_a_reopened_panel_follows_the_turn_and_answers_its_approval(world, tmp_path):
    from axon.runtime.daemon import DaemonServer
    daemon = DaemonServer(0, tmp_path / "ws")
    world.server.daemon = daemon
    world.model._turns = [
        AssistantTurn(blocks=[ToolUseBlock(id="t0", name="BrowserRead", input={})], stop_reason="tool_use"),
        AssistantTurn(blocks=[ToolUseBlock(id="t1", name="BrowserClick", input={"text": "Delete account"})],
                      stop_reason="tool_use"),
        AssistantTurn(blocks=[TextBlock(text="finished after the reload")], stop_reason="end_turn"),
    ]
    try:
        world.allow()
        tab = world.tab("/")
        panel = world.panel(tab)
        panel.send("delete it")
        assert "Delete account" in panel.wait_card()
        panel.close()
        chat = next(iter(world.server.chats.values()))
        assert chat.busy and chat.asks_state()["pending"]                 # closing the panel stopped nothing
        assert daemon.runtime(chat.session_id, create=False) is chat      # the page and a phone see the same request
        panel = world.panel(tab)
        assert "Delete account" in panel.wait_card()
        panel.press("Allow")
        bh.wait_for(lambda: "finished after the reload" in panel.steps(), 30, "the answer in the reopened panel")
        assert panel.steps().count("delete it") == 1 and world.site.count("/deleted") == 1     # asked once, pressed once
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


def test_a_daemon_turn_that_only_talks_is_asked_to_act_even_with_the_panel_closed(world, tmp_path):
    import threading
    from axon.runtime.daemon import DaemonServer
    daemon = DaemonServer(0, tmp_path / "ws")
    world.server.daemon = daemon
    release = threading.Event()
    turns = [AssistantTurn(blocks=[TextBlock(text="I will click it.")], stop_reason="end_turn"),
             AssistantTurn(blocks=[ToolUseBlock(id="t1", name="BrowserTabs", input={})], stop_reason="tool_use"),
             AssistantTurn(blocks=[TextBlock(text="done now")], stop_reason="end_turn")]
    answer = world.model.stream

    def slow(**kw):
        release.wait(20)                                     # until the panel is closed
        yield from answer(**kw)
    world.model.stream = slow
    world.model._turns = turns
    try:
        world.allow()
        panel = world.panel(world.tab("/"))
        panel.send("click Show more")
        bh.wait_for(lambda: world.server.chats and next(iter(world.server.chats.values())).busy, 20, "the turn")
        panel.close()
        release.set()
        bh.wait_for(lambda: len(world.model.requests) == 3, 30, "the second try")
        assert "without using the browser tools" in str(world.model.requests[1]["messages"][-1])
        chat_id = next(iter(world.server.chats))
        assert [e["text"] for e in world.bb.ChatLog.read(chat_id) if e["type"] == "user"] == ["click Show more"]
    finally:
        release.set()
        daemon.shutdown_runs()
        daemon.server_close()


def test_a_panel_whose_bridge_was_stopped_waits_for_reconnect(world):
    panel = world.panel(world.tab("/"))
    panel.eval("window.asked = []; chrome.runtime.sendNativeMessage = (host, msg, cb) => { asked.push(msg.reconnect); "
               "cb({ok: false, stopped: true}); }; 1")
    import socket
    with socket.socket() as s:                              # a port nothing listens on: Axon is gone
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    panel.eval(f"cfg.url = 'http://127.0.0.1:{dead}'; startPolling(); 1")     # what a lost connection does
    bh.wait_for(lambda: panel.eval("!document.getElementById('reconnect').hidden && asked.length > 1"), 60, "the Reconnect button")
    assert panel.eval("document.getElementById('connLabel').textContent") == "stopped"
    assert panel.eval("asked.every((r) => r === false)")                # losing the connection is not asking
    panel.eval("document.getElementById('reconnect').click(); 1", gesture=True)
    bh.wait_for(lambda: panel.eval("asked.includes(true)"), 30, "the request to start again")
    assert panel.eval("asked.filter((r) => r).length") == 1
