"""What a person does with their waiting messages, once for the terminal, the mouse and the web page."""
from __future__ import annotations

from typing import Any

OPS = ("edit", "drop", "up", "down", "now", "send", "clear")


def queue_path(agent: Any) -> Any:
    """``<session folder>/queue.json`` of the main agent's current session, or None."""
    from pathlib import Path

    from axon import storage
    store = getattr(agent, "session", None)
    root, sid = getattr(store, "session_dir", None), getattr(store, "active_session_id", None)
    if getattr(agent, "is_subagent", False) or not isinstance(root, Path) or not isinstance(sid, str) or not sid:
        return None
    return root / storage._sid_dirname(sid) / "queue.json"


def apply(agent: Any, op: str, item_id: int | None = None, text: str = "") -> tuple[bool, str]:
    """(done, what to tell the person). ``now`` also interrupts the running turn, so the message runs next."""
    q = agent.message_queue
    if op == "clear":
        n = len(q.yours())
        q.clear(mine=True)
        return True, f"Cleared {n} queued message(s)"
    if op == "send":
        n = q.release(item_id)
        return bool(n), f"{n} held message(s) will be sent" if n else "Nothing is held"
    if item_id is None:
        return False, "Which message? Give its number."
    if op == "edit":
        done, said = q.edit(item_id, text), f"Changed #{item_id}"
    elif op == "drop":
        done, said = q.remove(item_id), f"Removed #{item_id}"
    elif op in ("up", "down"):
        done, said = q.move(item_id, -1 if op == "up" else 1), f"Moved #{item_id} {op}"
    elif op == "now":
        done, said = q.first(item_id), f"Sending #{item_id} now"
        if done:
            cancel = getattr(agent, "cancel_current_turn", None)
            if callable(cancel) and getattr(agent, "busy", True):
                cancel()
    else:
        return False, f"Unknown queue action: {op}"
    return done, said if done else f"No queued message #{item_id} to {'remove' if op == 'drop' else 'move' if op in ('up', 'down') else op}."


def command(agent: Any, arg: str) -> tuple[bool, str] | None:
    """``/q drop 3``, ``/q edit 3 new words``, ``/q up 3``, ``/q now 3``, ``/q send``, ``/q clear``. None: *arg* is not one of
    these (it is a new message to queue)."""
    parts = arg.split(maxsplit=2)
    if not parts:
        return None
    op = {"rm": "drop", "remove": "drop", "delete": "drop", "empty": "clear", "reset": "clear"}.get(parts[0].lower(), parts[0].lower())
    if op not in OPS:
        return None
    if op in ("clear", "send") and len(parts) == 1:
        return apply(agent, op)
    if len(parts) == 1:
        return False, f"Usage: /q {op} <number>"
    number = parts[1].lstrip("#")
    if not number.isdecimal() or (op != "edit" and len(parts) > 2) or op == "clear":
        return None
    return apply(agent, op, int(number), parts[2] if len(parts) > 2 else "")
