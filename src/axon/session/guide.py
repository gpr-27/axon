"""
Readable views of what Axon knows, for a person looking into ``~/.axon``. Axon never reads them back, so they can be
deleted or edited without harm.

* ``logs/background.log``: one line when something beside the conversation starts and one when it ends, all projects.
* ``sessions/<id>/chat.json`` and ``README.md``: what a chat was about, what was uploaded, what ran beside it, what it
  remembered and changed. Both come from one dict, for a program and for a person. Only the chat that is running is
  written: the age of a folder's newest file decides about clean-up.

:func:`note` is called wherever something may have happened. It compares with what it wrote before and does nothing
when nothing changed. Every start and end is also a ``background`` entry of the project's journal. A chat that is
opened again takes its earlier messages and background work from that journal, once, then only reads what is new.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import threading
import time
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from axon import storage

LOG_NAME = "background.log"
LOG_MAX = 1_000_000
CLOSED = "ended when Axon closed"
ENCRYPTED = "This chat is encrypted: its text is only in session.jsonl."

PROMPTS_SHOWN, OUTPUTS_SHOWN = 50, 30
SLOW = 0.02                     # seconds: a guide that takes longer is not written between the tool calls of a turn

_SINCE = time.time()                  # what ended before this process started is history, not news
_LOCK = threading.RLock()


class _Chat:
    def __init__(self, workspace: Path, sid: str, project: Path) -> None:
        self.workspace, self.sid, self.project = workspace, sid, project
        self.name = storage._project_root(workspace).name or str(workspace)
        self.log = storage.axon_home() / "logs" / LOG_NAME
        self.rows: dict[str, dict[str, Any]] = {}      # what has been written about each piece of background work
        self.folder = project / "sessions" / sid
        self.agent: Any = None
        self.said_encrypted = False
        # from the journal
        self.offset = 0
        self.started = 0.0
        self.typed: list[tuple[float, str]] = []       # messages as older versions noted them (the terminal only)
        self.asked: list[tuple[float, str]] = []
        self.has_asked = False
        self.title = ""
        self.outputs: dict[str, str] = {}              # saved output -> the command or path it came from
        self.model = ""
        self.noted: list[tuple[float, str, str]] = []  # "#" memory notes: when, text, scope
        self.tokens = [0, 0]                           # in, out: the chat and its subagents
        self.cost = 0.0
        self.took = 0.0                                # how long the last write was
        # files read once, again only when they change
        self.manifests: dict[str, tuple[int, float, list[tuple[str, Path | None]]]] = {}
        self.compared: dict[tuple[str, Path], tuple[tuple[int, int], bool]] = {}
        self.histories: dict[str, tuple[int, list[Any]]] = {}


_CHATS: dict[tuple[str, str, str], _Chat] = {}


def one_line(text: Any, limit: int = 100) -> str:
    """Anything somebody typed or a program said, as one printable line without secrets."""
    from axon.session.activity import redact_text
    line = " ".join(redact_text(str(text or "")).split())
    line = "".join(c for c in line if c.isprintable())
    return line if len(line) <= limit else line[:limit - 1] + "…"


@functools.lru_cache(maxsize=1000)
def _said(text: str) -> str:
    """A message as :func:`one_line`, worked out once: it does not change, and masking is the slow part of a guide."""
    return one_line(text, 160)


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


def _new_entries(chat: _Chat) -> list[dict[str, Any]]:
    """This chat's lines of the project's journal that were not read yet. The first time that is all of it."""
    from axon.session.crypto import unseal
    try:
        with open(chat.project / "activity.jsonl", "rb") as f:
            if f.seek(0, os.SEEK_END) < chat.offset:          # replaced: only what is in it now is new
                chat.offset = 0
            f.seek(chat.offset)
            data = f.read()
    except OSError:
        return []
    data = data[:data.rfind(b"\n") + 1]                       # a line still being written is read next time
    chat.offset += len(data)
    out: list[dict[str, Any]] = []
    for raw in data.decode("utf-8", errors="replace").split("\n"):
        if raw.startswith("ENC:"):
            raw = unseal(raw) or ""
        if chat.sid not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict) and storage.split_subagent_id(entry.get("session_id") or "")[0] == chat.sid:
            out.append(entry)
    return out


def _read(chat: _Chat) -> list[dict[str, Any]]:
    """Take in what is new in the journal. Returns it."""
    entries = _new_entries(chat)
    for entry in entries:
        data, kind, t = entry.get("data"), entry.get("kind"), float(entry.get("t") or 0)
        data = data if isinstance(data, dict) else {}
        if kind == "tool" and data.get("full_output"):      # a subagent's output is saved in this chat's folder too
            chat.outputs[Path(str(data["full_output"])).name] = str(data.get("target") or data.get("name") or "")
        if kind == "turn_end":                               # subagents' turns cost money too
            chat.tokens[0] += int(data.get("input_tokens") or 0)
            chat.tokens[1] += int(data.get("output_tokens") or 0)
            chat.cost += float(data.get("cost_usd") or 0)
        if entry.get("session_id") != chat.sid:
            continue
        chat.started = chat.started or t
        if kind == "turn_start":
            chat.model = str(data.get("model") or chat.model)
        if kind == "memory" and data.get("success") is not False:
            chat.noted.append((t, str(data.get("text") or ""), str(data.get("scope") or "")))
        if kind == "turn_start" and "asked" in data:
            if not chat.has_asked and chat.typed and chat.typed[-1][1] == data["asked"]:
                chat.typed.pop()                             # the same message, noted twice
            chat.has_asked = True
            if data["asked"]:
                chat.asked.append((t, str(data["asked"])))
        elif kind == "steer":
            chat.asked += [(t, str(text)) for text in data.get("typed") or []]
        elif kind == "prompt" and not chat.has_asked and data.get("source") in ("typed", "queue", "print"):
            chat.typed.append((t, str(data.get("text") or "")))
        elif kind == "rename" and data.get("session") == chat.sid:
            chat.title = str(data.get("title") or "")
    return entries


def _still_running(pid: Any) -> bool:
    from axon.session.children import process_info
    try:
        return pid != os.getpid() and process_info(int(pid)) is not None
    except (TypeError, ValueError, OSError):
        return False


def _load(chat: _Chat) -> None:
    """What earlier processes recorded. What was still running when one of them died without closing is ended now."""
    open_by: dict[str, Any] = {}
    for entry in _read(chat):
        data = entry.get("data") or {}
        key = str(data.get("row") or "")
        if entry.get("kind") != "background" or not key:
            continue
        rec = chat.rows.setdefault(key, {"id": data.get("id"), "kind": data.get("kind"), "title": data.get("title") or "",
                                         "command": data.get("command") or "", "where": "", "error": "",
                                         "started": float(data.get("started") or entry.get("t") or 0),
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
    command = one_line(row.shell.command, 160) if kind == "shell" else ""
    return key, {"id": ident, "kind": kind, "title": one_line(title, 160), "command": command, "state": state,
                 "error": one_line(error, 120),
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
    data = {"action": action, "row": key, "id": rec["id"], "kind": rec["kind"], "title": rec["title"],
            "command": rec["command"], "where": rec["where"], "started": round(rec["started"], 3)}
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


def _take(chat: _Chat, row: Any) -> bool:
    """True when the row started or ended since it was last looked at."""
    key, new = _facts(row, chat)
    old = chat.rows.get(key)
    if old is None:
        if new["state"] != "running" and new["ended"] < _SINCE:
            return False                    # read back from an older chat
        chat.rows[key] = new
        _say(chat, key, new, "start")
        if new["state"] != "running":
            _say(chat, key, new, "finish")
        return True
    if old["state"] == "running" and new["state"] != "running":
        old.update(state=new["state"], error=new["error"], ended=new["ended"], where=new["where"] or old["where"])
        _say(chat, key, old, "finish")
        return True
    return False


# ── the guide of one chat ──
_UPLOADS = {"image": "Picture", "page": "Picture from the browser", "file": "File", "text": "Pasted text", "mention": "@file"}
_LABELS = {"shell": "Command", "turn": "Turn", "monitor": "Watch", "mcp": "MCP call", "schedule": "Scheduled job"}


@functools.lru_cache(maxsize=4000)
def _iso(t: float) -> str:
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def _relative(chat: _Chat, path: str | Path) -> str:
    """*path* as the chat's folder names it, "" when it is not a file in there."""
    p = Path(path)
    return p.relative_to(chat.folder).as_posix() if path and p.is_file() and chat.folder in p.parents else ""


def _background(chat: _Chat, hidden: bool) -> list[dict[str, Any]]:
    out = []
    for rec in sorted(chat.rows.values(), key=lambda r: r["started"]):
        state = rec["state"]
        if rec["error"] == CLOSED:
            state = CLOSED
        elif rec["error"] and not hidden:
            state = f"{state}: {rec['error']}"
        item = {"id": rec["id"], "kind": rec["kind"], "what": "" if hidden else rec["title"], "started": _iso(rec["started"]),
                "ended": _iso(rec["ended"]) if rec["ended"] else "", "state": state,
                "took": age(rec["ended"] - rec["started"]) if rec["ended"] else "", "output": _relative(chat, rec["where"])}
        if rec["command"] and not hidden:
            item["command"] = rec["command"]
        if rec["kind"] == "agent":
            steps = _relative(chat, chat.folder / "subagents" / f"{str(rec['id']).rpartition('#')[2]}.jsonl")
            if steps != item["output"]:
                item["transcript"] = steps
        out.append(item)
    return out


def _tasks(chat: _Chat, hidden: bool) -> list[dict[str, Any]]:
    try:
        raw = json.loads((chat.folder / "todos.json").read_text(encoding="utf-8"))
        raw = raw.get("todos") or [] if isinstance(raw, dict) else raw
        rows = [r for r in raw if isinstance(r, dict) and r.get("content")]
    except (OSError, ValueError, TypeError):
        return []
    done = {str(r.get("id")) for r in rows if r.get("status") == "completed"}
    return [{"id": str(r.get("id", "")), "text": "" if hidden else _said(str(r["content"])), "state": str(r.get("status") or "pending"),
             "waits_for": [str(x) for x in r.get("blockedBy") or [] if str(x) not in done],
             "done_by": one_line(r.get("owner") or "", 40)} for r in rows]


def _outputs(chat: _Chat, hidden: bool) -> list[dict[str, str]]:
    """The newest saved outputs, each with what it is."""
    try:
        files = sorted((p for p in (chat.folder / "outputs").iterdir() if p.is_file()), key=lambda p: (p.stat().st_mtime, p.name))
    except OSError:
        return []
    shells = {Path(r["where"]).name: r["command"] or r["title"] for r in chat.rows.values() if r["kind"] == "shell" and r["where"]}
    out = []
    for p in files[-OUTPUTS_SHOWN:]:
        if p.name in shells:
            what = f"output of the background command: {shells[p.name]}"
        elif chat.outputs.get(p.name):
            what = f"full output of: {chat.outputs[p.name]}"
        else:
            what = "full output of a tool call"
        out.append({"file": f"outputs/{p.name}", "what": "" if hidden else _said(what)})
    return out


def _uploads(chat: _Chat, hidden: bool) -> list[dict[str, Any]]:
    from axon.agent.attachments import load_index
    out = []
    for r in load_index(chat.folder):
        item = {"number": r.get("number"), "kind": r.get("kind"), "name": "" if hidden else r.get("name", ""),
                "file": "" if hidden else r.get("file", ""), "sent_with": r.get("sent_with"), "added": r.get("added", "")}
        if not hidden and not r.get("file"):
            item["came_from"] = r.get("came_from", "")
        if "sent_with" not in r:                   # noted by an older version: nobody knows
            del item["sent_with"]
        out.append(item)
    return out


def _memory_name(key: str) -> str:
    """Where a memory is, from the name of its history file."""
    places = {"file-global": "~/.axon/AXON.md", "file-project": "AXON.md", "file-local": "AXON.local.md",
              "global-notes__": "~/.axon/memory/", "auto__": "memory/", "repo__": ".axon/memory/"}
    start = next((p for p in places if key.startswith(p)), "")
    return places[start] + key[len(start):] if start else key.replace("__", "/")


def _memories(chat: _Chat, hidden: bool) -> list[dict[str, str]]:
    """What this chat saved, changed or forgot: the memory history's entries of this chat, and its "#" notes. The words
    of something forgotten are not repeated."""
    from axon.features import memory_history as mh
    from axon.memory.store import read_note
    from axon.memory.text import units
    found: list[tuple[float, str, str, str]] = []
    for key in mh.all_keys(chat.workspace):
        try:
            stamp = mh._log_path(chat.workspace, key).stat().st_mtime_ns
        except OSError:
            continue
        if stamp / 1e9 < chat.started - 1:
            continue
        cached = chat.histories.get(key)
        if cached is None or cached[0] != stamp:
            cached = chat.histories[key] = (stamp, mh.versions(chat.workspace, key))
        before: list[str] = []
        for e in cached[1]:
            after = [u.text for u in units(read_note(e.text, key).body)]
            if e.session == chat.sid:
                new, gone = [x for x in after if x not in before], [x for x in before if x not in after]
                if new or gone:
                    action = "changed" if new and gone else "saved" if new else "forgot"
                    found.append((e.ts, action, "; ".join(new), _memory_name(key)))
            before = after
    have = {_said(text) for _, _, text, _ in found}              # a version before this one noted "#" only in the journal
    found += [(t, "saved", text, f"{scope} memory") for t, text, scope in chat.noted if _said(text) not in have]
    return [{"at": _iso(t), "action": action, "text": "" if hidden or not text else _said(text), "file": name}
            for t, action, text, name in sorted(found)]


def _how(chat: _Chat, path: Path, original: Path | None) -> str:
    """What became of a file, against the copy taken before the chat first touched it ("" when nothing did)."""
    try:
        st = path.stat()
    except OSError:
        return "deleted" if original is not None else ""
    if original is None:
        return "created"
    signature = (st.st_mtime_ns, st.st_size)
    cached = chat.compared.get((str(path), original))
    if cached is None or cached[0] != signature:
        try:
            differs = st.st_size != original.stat().st_size or path.read_bytes() != original.read_bytes()
        except OSError:
            differs = True
        cached = chat.compared[(str(path), original)] = (signature, differs)
    return "edited" if cached[1] else ""


def _files_changed(chat: _Chat, hidden: bool) -> list[dict[str, str]]:
    """From the rewind points, which hold every file a turn was about to change (edit tools and shell commands)."""
    if hidden:
        return []
    try:
        turns = sorted((d for d in (chat.folder / "checkpoints").iterdir() if d.name.isdigit()), key=lambda d: int(d.name))
    except OSError:
        return []
    first: dict[str, Path | None] = {}
    last: dict[str, float] = {}
    for d in turns:
        try:
            stamp = (d / "manifest.json").stat().st_mtime_ns
            cached = chat.manifests.get(d.name)
            if cached is None or cached[0] != stamp:
                meta = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
                files = [(str(e["path"]), d / Path(str(e.get("blob") or f"{i}.bin")).name if e.get("existed") else None)
                         for i, e in enumerate(meta.get("files") or [])]
                cached = chat.manifests[d.name] = (stamp, float(meta.get("timestamp") or 0), files)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        for path, original in cached[2]:
            first.setdefault(path, original)
            last[path] = cached[1]
    out = []
    root = chat.workspace.resolve()
    for path, original in first.items():
        how = _how(chat, Path(path), original)
        if how:
            shown = Path(path).relative_to(root).as_posix() if root in Path(path).parents else short_path(path)
            out.append({"path": _said(shown), "how": how, "when": _iso(last[path])})
    return sorted(out, key=lambda f: (f["when"], f["path"]))


def _view(chat: _Chat, main: Any) -> dict[str, Any]:
    """The facts of one chat, or {} while it has no message. chat.json is this dict, README.md is made from it."""
    prompts = chat.typed + chat.asked
    if not prompts:
        return {}
    hidden = encrypted()
    from axon.session.store import without_chips
    title = "" if hidden else one_line(getattr(main, "session_title", "") or chat.title or without_chips(prompts[0][1]), 80)
    view = {"title": title, **({"note": ENCRYPTED} if hidden else {}), "project": chat.name, "folder": str(chat.workspace),
            "started": _iso(chat.started or prompts[0][0]), "last_message": _iso(prompts[-1][0]),
            "open_again": f"axon --resume {chat.sid}", "model": chat.model or str(getattr(main.settings, "model", "") or ""),
            "messages": [{"number": n, "at": _iso(t), "text": "" if hidden else _said(text)} for n, (t, text) in enumerate(prompts, 1)],
            "uploads": _uploads(chat, hidden), "background": _background(chat, hidden), "tasks": _tasks(chat, hidden),
            "memories": _memories(chat, hidden), "files_changed": _files_changed(chat, hidden), "outputs": _outputs(chat, hidden),
            "tokens": {"input": chat.tokens[0], "output": chat.tokens[1]} if any(chat.tokens) else {},
            "cost_usd": round(chat.cost, 6)}
    return {k: v for k, v in view.items() if v not in ([], {})}


_MARKS = re.compile(r"""\\(?=[!-/:-@\[-`{-~])     # a backslash that would hide the character after it
    | [`*|]                                         # code, emphasis, a table cell
    | (?<![^\W_])_ | _(?![^\W_])                    # emphasis; not the _ inside a_name
    | (?<=\S)~                                      # the end of struck-out words; not ~/folder
    | (?<=\])[(\[:]                                 # what makes [words] a link or a picture
    | ^[#>+=-]                                      # a heading, a quote, a list""", re.X)


def md(text: Any) -> str:
    """Somebody's words inside Markdown: they cannot make a link, a picture, a heading, a table cell or HTML. Harmless
    characters stay as they are, for whoever reads the page as plain text."""
    return re.sub(r"<(?=[A-Za-z/!?])", "&lt;", _MARKS.sub(r"\\\g<0>", str(text)))


def code(text: str) -> str:
    """*text* as inline code that it cannot end, also inside a table."""
    fence = "`" * (max((len(run) for run in re.findall("`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}".replace("|", "\\|")


def _clock(iso: str, started: str) -> str:
    t = datetime.fromisoformat(iso)
    return f"{t:%H:%M}" if iso[:10] == started[:10] else f"{t.day} {t:%b %H:%M}"


def _date(iso: str) -> str:
    t = datetime.fromisoformat(iso)
    return f"{t.day} {t:%b %Y, %H:%M}"


def _link(label: str, path: str) -> str:
    return f"[{label}]({quote(path)})"


def _render(view: dict[str, Any], chat: _Chat) -> str:
    hidden, started = "note" in view, view["started"]
    out = [f"# {'Encrypted chat' if hidden else md(view['title'])}", ""]
    if hidden:
        out += [ENCRYPTED, ""]
    out += [f"- Project: {md(view['project'])} ({code(view['folder'])})",
            f"- Started: {_date(started)} · last message: {_date(view['last_message'])}",
            f"- Open it again: `{view['open_again']}`", "", "## What you asked", ""]
    out += [f"{m['number']}. {_clock(m['at'], started)}" + (f" · {md(m['text'])}" if m["text"] else "")
            for m in view["messages"][-PROMPTS_SHOWN:]]
    if view.get("uploads"):
        out += ["", "## What you uploaded", "", "| When | What | Sent with | Look at |", "|---|---|---|---|"]
        for u in view["uploads"]:
            what = _UPLOADS.get(u["kind"], "File") + (f": {md(u['name'])}" if u["name"] else "")
            sent = "" if "sent_with" not in u else "not sent" if u["sent_with"] is None else f"message {u['sent_with']}"
            look = _link("open", u["file"]) if u["file"] else code(short_path(u["came_from"])) if u.get("came_from") else ""
            out.append(f"| {_clock(u['added'], started) if u['added'] else ''} | {what} | {sent} | {look} |")
    if view.get("background"):
        out += ["", "## In the background", "", "| Started | What | State | Took | Look at |", "|---|---|---|---|---|"]
        for b in view["background"]:
            if b["kind"] == "agent":
                what = f"Agent {b['id'].removeprefix('agent ')}"
            else:
                what = f"{_LABELS.get(b['kind'], 'Task')} {b['id'] if b['kind'] != 'schedule' else ''}".rstrip()   # ids are Axon's
            command = b.get("command", "")
            if command and command == b["what"]:
                what = f"{what}: {code(command)}"
            elif b["what"]:
                what = f"{what}: {md(b['what'])}" + (f" ({code(command)})" if command else "")
            links = [_link("report" if b.get("transcript") else "every step" if b["kind"] == "agent" else "output", b["output"])] if b["output"] else []
            links += [_link("every step", b["transcript"])] if b.get("transcript") else []
            out.append(f"| {_clock(b['started'], started)} | {what} | {md(b['state'])} | {b['took']} | {' · '.join(links)} |")
    if view.get("tasks"):
        out += ["", "## Tasks", ""]
        for t in view["tasks"]:
            notes = (["in progress"] if t["state"] == "in_progress" else []) + ([f"waits for {', '.join(t['waits_for'])}"] if t["waits_for"] else [])
            text = md(t["text"]) or f"task {md(t['id'])}"
            out.append(f"- [{'x' if t['state'] == 'completed' else ' '}] {text}" + (f" ({md('; '.join(notes))})" if notes else ""))
    if view.get("files_changed"):
        out += ["", "## Files this chat changed", ""]
        out += [f"- {code(f['path'])} {f['how']}, {_clock(f['when'], started)}" for f in view["files_changed"]]
    if view.get("memories"):
        out += ["", "## Memories from this chat", ""]
        out += [f"- {_clock(m['at'], started)} · {m['action']} in {code(m['file']) if '.' in m['file'] else m['file']}" + (f": {md(m['text'])}" if m["text"] else "")
                for m in view["memories"]]
    rows = []
    with contextlib.suppress(OSError):
        for p in sorted(chat.folder.iterdir()):
            if p.name in ("README.md", "writer.lease") or p.name.startswith(".") or p.name.endswith(".lock") or (p.is_dir() and not any(p.iterdir())):
                continue
            if p.name == "outputs" and p.is_dir():
                if hidden:
                    rows.append(("outputs/", storage.SESSION_ENTRIES["outputs"]))
                rows += [] if hidden else [(o["file"], o["what"]) for o in view.get("outputs", [])]
            else:
                rows.append((p.name + ("/" if p.is_dir() else ""), storage.SESSION_ENTRIES.get(p.name, "")))
    if rows:
        out += ["", "## Files in this folder", "", "| File | What it is |", "|---|---|"]
        out += [f"| {code(name)} | {md(what)} |" for name, what in rows]
    return "\n".join(out) + "\n"


def _write(chat: _Chat, main: Any) -> None:
    from axon.session.layout import write_if_changed
    if not chat.folder.is_dir():
        return
    started = time.perf_counter()
    _read(chat)
    view = _view(chat, main)
    if view:
        write_if_changed(chat.folder / "chat.json", json.dumps(view, indent=2, ensure_ascii=False) + "\n")
        write_if_changed(chat.folder / "README.md", _render(view, chat))
    chat.took = time.perf_counter() - started


def _current(agent: Any) -> tuple[Any, str]:
    from axon.agent.subagent import _main_agent
    main = _main_agent(agent)
    sid = getattr(getattr(main, "session", None), "active_session_id", "")
    return main, storage.split_subagent_id(sid)[0] if isinstance(sid, str) else ""


def chat_id(agent: Any) -> str:
    """The chat *agent* works in, for a subagent that of its main agent ("" without one)."""
    try:
        return _current(agent)[1]
    except Exception:  # noqa: BLE001 - a stand-in without a session
        return ""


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


def note(agent: Any, rows: list[Any] | None = None, mid_turn: bool = False) -> None:
    """Something may have happened. Without *rows* (the end of a batch or a turn) the chat's guide is brought up to
    date too; with them (the idle prompt, once a second) only when something started or ended. *mid_turn*: more tool
    calls follow, so a guide that is slow to make waits for the end of the turn. Never raises."""
    try:
        main, sid = _current(agent)
        full = rows is None
        if rows is None:
            from axon.ui.agent_panel import task_rows
            rows = task_rows(main)
        if not sid and not rows:
            return
        with _LOCK:
            opened = (str(storage.axon_home()), str(main.settings.workspace), sid) not in _CHATS
            current = _chat_of(main, sid) if sid else None
            changed = full or opened
            for row in rows:
                source = next((getattr(row, a) for a in ("shell", "watch", "task", "job") if hasattr(row, a)), None)
                chat = _chat_of(main, str(getattr(source, "session_id", "") or sid))     # it may belong to an earlier chat
                if chat is not None and _take(chat, row) and chat is current:
                    changed = True
            if current is not None and changed and not (mid_turn and current.took > SLOW):
                _write(current, main)
        if current is not None and opened:                 # a chat started (or went on): the one before it has ended
            from axon.session.layout import refresh_guides
            refresh_guides(current.workspace)
    except Exception:  # noqa: BLE001 - a view for a person must never disturb a turn
        pass


def sent(agent: Any, texts: str) -> None:
    """A message of the person went out: the uploads it carries are marked with its number. Never raises."""
    try:
        from axon.agent import attachments
        main, sid = _current(agent)
        with _LOCK:
            chat = _chat_of(main, sid) if sid else None
            if chat is None:
                return
            _read(chat)
            prompts = chat.typed + chat.asked
            message = "" if encrypted() or not prompts else _said(prompts[-1][1])
            with storage.for_session(chat.workspace, sid):
                attachments.mark_sent(texts, len(prompts) or 1, message)
    except Exception:  # noqa: BLE001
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
                if agent is not None and _current(agent)[1] == chat.sid:
                    _write(chat, agent)
            from axon.session.layout import refresh_guides
            for workspace in {chat.workspace for chat in _CHATS.values() if chat.project.is_dir()}:
                refresh_guides(workspace)
    except Exception:  # noqa: BLE001
        pass
