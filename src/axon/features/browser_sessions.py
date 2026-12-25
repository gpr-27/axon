"""Side-panel chats as sessions of the daemon.

When the daemon hosts Axon in Chrome, a panel chat is a :class:`~axon.features.dash_runtime.Runtime` like a chat of the
page: same run store, numbered events and approvals. The turn belongs to the daemon, not to the request that started it,
so a panel that is closed or reloaded comes back and follows it from the last event number it saw. Without a daemon
(``axon browser --daemon``, ``/browser``) the bridge keeps running turns inside the request, as before."""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Callable

from axon.features import browser_bridge as bb

PANEL = "the Chrome panel"
NUDGED = "(Axon asked the model to use the browser tools)"      # not the person's words: not in the panel's chat
_HIDDEN = frozenset({"user", "turn_start", "idle", "run_state", "input_state", "queued", "steer", "notify"})


def panel_event(d: dict[str, Any]) -> dict[str, Any] | None:
    """A runtime event in the shape the panel draws. None: the panel has nothing to show for it."""
    kind = d.get("type")
    if kind in _HIDDEN:
        return None
    if kind == "turn_end":
        return {**d, "type": "result"}
    if kind == "interrupted":
        return {"type": "result", "result": "Stopped.", "is_error": True, "stop_reason": "interrupted"}
    if kind == "error":
        return {"type": "result", "result": str(d.get("message") or "The turn failed."), "is_error": True}
    return d


def _record(rt: Any, log: Any, server: Any, chat_id: str) -> None:
    """Write the chat's log from the runtime's events, whether or not a panel is reading them."""
    store = rt.hub.sink

    def sink(kind: str, d: dict[str, Any], seq: int) -> None:
        store(kind, d, seq)
        if kind == "user" and d.get("text") != NUDGED:
            text, turn = str(d.get("text") or ""), server.turns.get(chat_id)
            if turn is not None and turn.logged == text:
                turn.logged = None              # written when it came in, before the picture of its page
            else:
                log.user(text)
        elif (out := panel_event(d)) is not None:
            log.add(out)
        if kind == "idle":
            log.flush_text()
    rt.hub.sink = sink


def runtime(server: Any, chat_id: str, new: bool = False, model: str | None = None, effort: str | None = None,
            provider: str | None = None) -> Any:
    """The daemon runtime of one panel chat, built (or resumed) when there is none."""
    from axon.features.dash_runtime import Runtime
    from axon.features.sdk import build_agent
    daemon = server.daemon
    provider = provider if isinstance(provider, str) and re.match(r"^[A-Za-z0-9_.-]{1,64}$", provider) else None
    changes: dict[str, Any] = {k: v for k, v in (("model", model or None), ("effort", effort if effort in bb.EFFORTS else None),
                                                 ("provider", provider)) if v}
    choice = (changes.get("model"), changes.get("effort"), provider, server.library_rev)
    with server.session_lock:
        rt = server.chats.get(chat_id)
        if rt is not None and not rt.hub.closed and (rt.busy or (not new and rt.choice == choice)):
            server.chats.move_to_end(chat_id)
            return rt
        if rt is not None:
            _forget(server, chat_id)
        sid = "" if new else bb.ChatLog.session_id(chat_id)
        if sid:
            changes.update(resume=sid, fork_if_busy=True)
        options = dataclasses.replace(server.defaults, **changes) if changes else server.defaults
        rt = Runtime("", None, options.workspace, core=daemon.core)
        try:
            agent = build_agent(options, on_event=rt._tee)
        except Exception:
            if not sid:
                raise
            agent = build_agent(dataclasses.replace(options, resume=None), on_event=rt._tee)    # the stored session is gone
        rt.agent, rt.attached, rt.choice = agent, True, choice
        rt.hook_turns()
        agent.on_approval = rt.approver        # the panel, the page and a phone can all answer; the first one counts
        agent.decline_ends_turn = True
        rt.install_web_tools()
        rt.key = rt.session_id
        with rt.hub.order:
            rt.hub._prepare()                    # numbers go on from the stored record before the first one is read
        log = bb.ChatLog(chat_id)
        _record(rt, log, server, chat_id)
        rt.chat_log = log
        log.add({"type": "system", "subtype": "init", "session_id": rt.session_id})     # how a restart finds the session
        server.chats[chat_id] = rt
        with daemon.lock:
            daemon.rts[rt.key] = rt
        for old in [k for k, v in server.chats.items() if k != chat_id and not v.busy][:max(0, len(server.chats) - bb.MAX_LIVE_SESSIONS)]:
            _forget(server, old)
    bb.get_bridge().grace = 20.0               # a panel that reloads is back within this
    return rt


def _forget(server: Any, chat_id: str) -> None:
    rt = server.chats.pop(chat_id)
    with server.daemon.lock:
        if server.daemon.rts.get(rt.key) is rt:
            del server.daemon.rts[rt.key]
    rt.close()


def stop(server: Any, chat_id: str | None, panel: str | None, everything: bool, reporting: str = "") -> int:
    """Stop the daemon turns of one chat, of one panel's chats, or all of them."""
    with server.session_lock:
        hits = [rt for key, rt in server.chats.items() if everything or (chat_id and key == chat_id)
                or (panel and getattr(rt.agent, "_axon_panel", None) == panel)]
    stopped = 0
    for rt in hits:
        if rt.busy:
            stopped += 1
            owner = getattr(rt.agent, "_axon_panel", None)
            if owner:
                bb.get_bridge().cancel(owner, reporting=reporting)
            rt.cancel()
    return stopped


def snapshot(server: Any, chat_id: str) -> dict[str, Any] | None:
    """For a panel that opens a chat that is running: everything so far, where to go on, and what waits for an answer."""
    rt = server.chats.get(chat_id)
    if rt is None or not rt.busy:
        return None
    with rt.hub.order:                          # nothing gets a number while the log is read
        rt.chat_log.flush_text()
        events = bb.ChatLog.read(chat_id)
        after = rt.hub.seq
    return {"events": events, "live": {"after": after, "epoch": rt.hub.epoch}, "asks": rt.asks_state()["asks"]}


def follow(rt: Any, after: int, write: Callable[[dict[str, Any]], None]) -> None:
    """Send the events after number *after* until the turn is over. Each carries its number as ``seq``."""
    while True:
        events, gap = rt.hub.read(after, timeout=5.0)
        if gap:
            write({"type": "axon_gap"})          # the panel reads the chat again
            return
        for seq, d in events:
            after = seq
            if (out := panel_event(d)) is not None:
                write({**out, "seq": seq})
            if d.get("type") == "idle" and not d.get("queue"):
                write({"type": "axon_done", "seq": seq})
                return
        if not events:
            if rt.hub.closed or not rt.busy:
                write({"type": "axon_done", "seq": after})
                return
            write({"type": "axon_ping"})         # finds a panel that went away
