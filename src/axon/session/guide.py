"""
Readable views of what Axon knows, for a person looking into ``~/.axon``. Axon never reads them back, so they can be
deleted or edited without harm.

* ``logs/background.log``: one line when something beside the conversation starts and one when it ends, all projects.

:func:`note` is called wherever something may have happened. It compares with what it wrote before and does nothing
when nothing changed. Every start and end is also a ``background`` entry of the project's journal, which is how a chat
that is opened again knows what was said about it already.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any

from axon import storage

LOG_NAME = "background.log"
LOG_MAX = 1_000_000
CLOSED = "ended when Axon closed"
ENCRYPTED = "This chat is encrypted: its text is only in session.jsonl."

_SINCE = time.time()                  # what ended before this process started is history, not news
_LOCK = threading.RLock()


class _Chat:
    def __init__(self, workspace: Path, sid: str, project: Path) -> None:
        self.workspace, self.sid, self.project = workspace, sid, project
        self.name = storage._project_root(workspace).name or str(workspace)
        self.log = storage.axon_home() / "logs" / LOG_NAME
        self.rows: dict[str, dict[str, Any]] = {}      # what has been written about each piece of background work
        self.agent: Any = None
        self.said_encrypted = False


_CHATS: dict[tuple[str, str, str], _Chat] = {}


def one_line(text: Any, limit: int = 100) -> str:
    """Anything somebody typed or a program said, as one printable line without secrets."""
    from axon.session.activity import redact_text
    line = " ".join(redact_text(str(text or "")).split())
    line = "".join(c for c in line if c.isprintable())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def encrypted() -> bool:
    from axon.session.crypto import passphrase
    return bool(passphrase())


def age(seconds: float) -> str:
    from axon.agent.shell_notices import age as text
    return text(seconds)


def short_path(path: str | Path) -> str:
    s = str(path)
    home = str(Path.home())
    return "~" + s[len(home):] if s == home or s.startswith(home + os.sep) else s


def _journal_entries(chat: _Chat, *kinds: str) -> list[dict[str, Any]]:
    """This chat's lines of the project's journal (read once per chat: it can be long)."""
    from axon.session.crypto import unseal
    out: list[dict[str, Any]] = []
    with contextlib.suppress(OSError):
        with open(chat.project / "activity.jsonl", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if raw.startswith("ENC:"):
                    raw = unseal(raw) or ""
                if chat.sid not in raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("session_id") == chat.sid and entry.get("kind") in kinds:
                    out.append(entry)
    return out


def _still_running(pid: Any) -> bool:
    from axon.session.children import process_info
    try:
        return pid != os.getpid() and process_info(int(pid)) is not None
    except (TypeError, ValueError, OSError):
        return False


def _load(chat: _Chat) -> None:
    """What earlier processes recorded. What was still running when one of them died without closing is ended now."""
    open_by: dict[str, Any] = {}
    for entry in _journal_entries(chat, "background"):
        data = entry.get("data") or {}
        key = str(data.get("key") or "")
        if not key:
            continue
        rec = chat.rows.setdefault(key, {"id": data.get("id"), "kind": data.get("kind"), "title": data.get("title") or "",
                                         "where": "", "error": "", "started": float(data.get("started") or entry.get("t") or 0),
                                         "ended": 0.0, "state": "running"})
        rec["where"] = data.get("where") or rec["where"]
        if data.get("action") == "finish":
            rec.update(state=data.get("status") or "finished", error=data.get("error") or "",
                       ended=rec["started"] + float(data.get("elapsed_s") or 0))
            open_by.pop(key, None)
        else:
            open_by[key] = entry.get("pid")
    for key, pid in open_by.items():
        if not _still_running(pid):
            chat.rows[key].update(state="stopped", error=CLOSED)
            _say(chat, key, chat.rows[key], "finish")


def _where(row: Any, kind: str, chat: _Chat) -> str:
    """The file that holds its output, "" when there is none."""
    folder = chat.project / "sessions" / chat.sid
    if kind == "agent":
        report = str(getattr(row, "report_path", "") or "")
        path = Path(report) if report else folder / "subagents" / f"{row.index}.jsonl"
    elif kind in ("shell", "monitor"):
        shell = row.shell if kind == "shell" else row.watch.shell
        path = Path(shell.log_path) if getattr(shell, "log_path", None) else None
    elif kind == "turn":
        path = folder / storage.SESSION_FILE
    else:
        path = None
    return str(path) if path is not None and path.is_file() else ""


def _facts(row: Any, chat: _Chat) -> tuple[str, dict[str, Any]]:
    from axon.ui.agent_panel import LIVE, ended_at
    kind = str(getattr(row, "kind", "") or "agent")
    status = str(row.status)
    state = "running" if status in LIVE else {"completed": "finished", "cancelled": "stopped", "exhausted": "stopped"}.get(status, "failed")
    error = ""
    if state == "failed":
        error = str(getattr(row, "error_msg", "") or "").replace("exited with code", "exit code")
    elif status == "exhausted":
        error = "reached its step limit"
    started = float(getattr(row, "start_time", 0.0) or 0.0)
    ident = f"agent #{row.index}" if kind == "agent" else str(row.id)
    # A resumed subagent is a new run; a resumed chat counts its commands from 1 again, so those carry their start.
    key = f"agent:{row.id}:{getattr(row, 'runs', 1)}" if kind == "agent" else f"{kind}:{row.id}:{int(started)}"
    title = str(getattr(row, "title", "") or ident)
    return key, {"id": ident, "kind": kind, "title": one_line(title, 160), "state": state, "error": one_line(error, 120),
                 "started": started or time.time(), "ended": 0.0 if state == "running" else ended_at(row),
                 "where": _where(row, kind, chat)}


def _log_line(chat: _Chat, when: float, what: str, ident: str, rest: str) -> None:
    line = f"{datetime.fromtimestamp(when):%Y-%m-%d %H:%M:%S}  {one_line(chat.name, 40):<8}  {what:<8}  {ident:<8}  {rest}"
    with contextlib.suppress(OSError):
        storage.ensure_dir(chat.log.parent)
        if chat.log.is_file() and chat.log.stat().st_size > LOG_MAX:
            os.replace(chat.log, chat.log.with_name("background.1.log"))
        storage.append_line(chat.log, line.rstrip(), fsync=False)


def _say(chat: _Chat, key: str, rec: dict[str, Any], action: str) -> None:
    """One start or end: a line in the log and an entry in the journal."""
    from axon.session import activity
    took = max(0.0, rec["ended"] - rec["started"]) if rec["ended"] else 0.0
    data = {"action": action, "key": key, "id": rec["id"], "kind": rec["kind"], "title": rec["title"],
            "where": rec["where"], "started": round(rec["started"], 3)}
    if action == "finish":
        data.update(status=rec["state"], error=rec["error"], elapsed_s=round(took, 3))
    activity.record("background", data, workspace=chat.workspace, session_id=chat.sid)
    hidden = encrypted()
    if hidden and not chat.said_encrypted:
        chat.said_encrypted = True
        _log_line(chat, time.time(), "note", "", ENCRYPTED)
    parts = [] if hidden else [rec["title"]]
    if action == "finish":
        parts += ["" if hidden else rec["error"], age(took) if rec["ended"] else "", short_path(rec["where"]) if rec["where"] else ""]
    when = rec["started"] if action == "start" else (rec["ended"] or time.time())
    _log_line(chat, when, "started" if action == "start" else rec["state"], rec["id"], " · ".join(p for p in parts if p))


def _take(chat: _Chat, row: Any) -> None:
    key, new = _facts(row, chat)
    old = chat.rows.get(key)
    if old is None:
        if new["state"] != "running" and new["ended"] < _SINCE:
            return                          # read back from an older chat
        chat.rows[key] = new
        _say(chat, key, new, "start")
        if new["state"] != "running":
            _say(chat, key, new, "finish")
    elif old["state"] == "running" and new["state"] != "running":
        old.update(state=new["state"], error=new["error"], ended=new["ended"], where=new["where"] or old["where"])
        _say(chat, key, old, "finish")


def _current(agent: Any) -> tuple[Any, str]:
    from axon.agent.subagent import _main_agent
    main = _main_agent(agent)
    sid = getattr(getattr(main, "session", None), "active_session_id", "")
    return main, storage.split_subagent_id(sid)[0] if isinstance(sid, str) else ""


def _chat_of(main: Any, sid: str) -> _Chat | None:
    workspace = Path(main.settings.workspace)
    cache = (str(storage.axon_home()), str(workspace), sid)
    chat = _CHATS.get(cache)
    if chat is None:
        project = storage.project_dir(workspace, create=False)
        if not sid or not project.is_dir():
            return None
        chat = _CHATS[cache] = _Chat(workspace, sid, project)
        _load(chat)
    chat.agent = weakref.ref(main)
    return chat


def note(agent: Any, rows: list[Any] | None = None) -> None:
    """Something may have started or ended. Cheap when nothing did. Never raises."""
    try:
        main, sid = _current(agent)
        if rows is None:
            from axon.ui.agent_panel import task_rows
            rows = task_rows(main)
        if not rows:
            return
        with _LOCK:
            for row in rows:
                source = next((getattr(row, a) for a in ("shell", "watch", "task", "job") if hasattr(row, a)), None)
                chat = _chat_of(main, str(getattr(source, "session_id", "") or sid))     # it may belong to an earlier chat
                if chat is not None:
                    _take(chat, row)
    except Exception:  # noqa: BLE001 - a view for a person must never disturb a turn
        pass


def close() -> None:
    """Axon is closing, after its background commands were stopped: nothing stays "running". Never raises."""
    try:
        with _LOCK:
            for chat in list(_CHATS.values()):
                if not chat.project.is_dir():
                    continue
                agent = chat.agent() if chat.agent is not None else None
                if agent is not None:
                    note(agent)
                for key, rec in chat.rows.items():
                    if rec["state"] == "running":
                        rec.update(state="stopped", error=CLOSED, ended=time.time())
                        _say(chat, key, rec, "finish")
    except Exception:  # noqa: BLE001
        pass
