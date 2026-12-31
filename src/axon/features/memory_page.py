"""``~/.axon/MEMORIES.md`` and ``memories.json``: everything Axon remembers in one place, for the person.

Every statement with the day it was saved, who saved it, the chat it came from and the file it is in. Both are written again
after a change to a note, and when a chat starts or ends. The notes stay where they are: no memory is ever read from here.

Notes inside a repository are read only while Axon works in it: any other folder may be gone, far away or guarded by the
system. For those, ``memories.json`` says what was there the last time."""
from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from axon import storage
from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.memory import text as tx

_log = logging.getLogger(__name__)

PAGE, DATA = "MEMORIES.md", "memories.json"
LINES_SHOWN = 15                       # of one memory on the page; memories.json has all of it
KINDS = {"user": "About you", "feedback": "How you want things done", "project": "About the project",
         "reference": "Commands and references"}
_BY = (("user", "you"), ("dashboard", "you, in the app"), ("auto-capture", "Axon, from what you typed"),
       ("model", "the model"), ("dream", "/dream"), ("import", "an import"), ("the repository", "the repository"),
       ("outside edit", "an edit of the file"))
_FOOT = ("Instructions you wrote yourself are not listed here. They are in `AXON.md` in this folder (every project) and in "
         "`AXON.md` in a project's own folder.")

_seen: dict[tuple[Path, Path], tuple[Any, list[dict[str, Any]]]] = {}      # a note is read again only when it or its history changed
_here = threading.local()


@contextlib.contextmanager
def after(ws: Path) -> Iterator[None]:
    """Write the page once when the outermost of these ends: importing 500 notes is one update."""
    _here.depth = getattr(_here, "depth", 0) + 1
    try:
        yield
    finally:
        _here.depth -= 1
        if not _here.depth:
            refresh(ws)


def refresh(ws: Path | None = None) -> None:
    """Bring both files up to date. Never raises: a view must not stop a memory from being saved."""
    from axon.memory import store as ms
    from axon.session.layout import write_if_changed
    try:
        home, st = storage.axon_home(), ms.get()
        with st.writing(1.0) if st is not None else contextlib.nullcontext():      # another Axon may be writing the same page
            data = collect(home, Path(ws) if ws is not None else None)
            if data["count"] or (home / PAGE).exists():
                write_if_changed(home / DATA, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                write_if_changed(home / PAGE, render(data))
    except Exception as e:  # noqa: BLE001
        _log.debug("the page of memories was not written: %s", e)


def _stamp(p: Path) -> tuple[int, int]:
    try:
        st = p.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


def pieces(body: str) -> list[str]:
    """A list says one thing per bullet, any other note is one piece."""
    found = tx.units(body)
    return [u.text for u in found] if found and all(u.bullet for u in found) else [body.strip()]


def _statements(home: Path, note: Path, log: Path, scope: str) -> list[dict[str, Any]]:
    """What one note says. A statement's day, author and chat are those of the version that first had these words."""
    from axon.memory.store import read_note
    stamp = (_stamp(note), _stamp(log))
    hit = _seen.get((note, log))
    if hit and hit[0] == stamp:
        return hit[1]
    m = mf.parse_memory(note, scope)
    if m is None:
        return []
    first: dict[str, mh.Entry] = {}
    for e in mh.read_log(log):
        body = read_note(e.text, note.name).body
        for text in (body, *(u.text for u in tx.units(body))):
            first.setdefault(tx.norm(text), e)
    out = []
    for text in pieces(m.body):
        e = first.get(tx.norm(text))
        title = mf.redact(m.name)
        row = {"text": mf.redact(text), "title": title, "kind": KINDS.get(m.type, KINDS["project"]),
               "saved": datetime.fromtimestamp(e.ts).astimezone().isoformat(timespec="seconds") if e else m.created,
               "by": next((who for start, who in _BY if e and e.actor.startswith(start)), ""),
               "chat": e.session if e else "", "file": str(note.relative_to(home) if note.is_relative_to(home) else note)}
        if text != m.body.strip() or re.match(re.escape(tx.norm(title).rstrip(".…!? ")) + r"\W*(?:\s|$)", tx.norm(text)):
            del row["title"]                      # it only names the list, or the text starts with it
        if scope == "repo":
            row["in_repository"] = True
        out.append(row)
    _seen[note, log] = (stamp, out)
    return out


def _folder(home: Path, notes: Path, history: Path, scope: str) -> list[dict[str, Any]]:
    out = [row for p in mf.memory_files(notes) for row in _statements(home, p, history / mh.log_name(mh.note_key(scope, p.name)), scope)]
    return sorted(out, key=lambda r: str(r["saved"]), reverse=True)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def collect(home: Path, ws: Path | None) -> dict[str, Any]:
    """Every memory: those for all projects, then project by project, the one opened last first."""
    current, own = (storage.project_key(ws), mf.scope_dir(ws, "repo")) if ws is not None else ("", None)
    before = {p.get("key"): [r for r in p.get("memories") or [] if isinstance(r, dict) and r.get("in_repository")]
              for p in _read(home / DATA).get("projects") or [] if isinstance(p, dict)}
    projects = []
    for d in (home / "projects").glob("*/"):
        meta = _read(d / "project.json")
        if not meta:
            continue
        history = d / "memory-history"
        rows = _folder(home, mf.scope_dir(ws, "project") if ws is not None and d.name == current else d / "memory", history, "project")
        kept = before.get(d.name, [])
        if ws is not None and own is not None and d.name == current:
            kept = [r for r in kept if Path(str(r.get("file"))).parent != own and Path(str(r.get("file"))).is_file()]     # of a subfolder
            rows += _folder(home, own, history, "repo")
        rows += kept
        if rows:
            folder = str(meta.get("workspace") or "")
            projects.append((str(meta.get("last_opened") or ""), {
                "name": str(meta.get("name") or Path(folder).name or d.name), "folder": folder, "key": d.name,
                "memories": sorted(rows, key=lambda r: str(r.get("saved")), reverse=True)}))
    everywhere = _folder(home, home / "memory", home / "memory-history", "global")
    found = [p for _, p in sorted(projects, key=lambda x: x[0], reverse=True)]
    chats: dict[str, dict[str, str]] = {}
    for rows in (everywhere, *(p["memories"] for p in found)):
        for i, r in enumerate(rows):
            rows[i] = {**r, "chat": _chat(home, str(r.get("chat") or ""), chats)} if r.get("chat") else {k: v for k, v in r.items() if k != "chat"}
    agents = [{"agent": p.parent.name, "file": p.relative_to(home).as_posix(), "changed": datetime.fromtimestamp(p.stat().st_mtime).date().isoformat()}
              for p in sorted((home / "agent-memory").glob("*/*.md"))]
    return {"about": "Everything Axon remembers. Axon writes this file; change a memory with /memory or in its own file.",
            "count": len(everywhere) + sum(len(p["memories"]) for p in found) + len(agents),
            "every_project": everywhere, "projects": found, "subagents": agents}


def _chat(home: Path, sid: Any, known: dict[str, dict[str, str]]) -> dict[str, str]:
    """The chat a memory came from: its id, and its name and page while they are there."""
    if isinstance(sid, dict):                                  # kept from the last time
        sid = str(sid.get("id") or "")
    if sid not in known:
        known[sid] = {"id": sid}
        page = next((d / "README.md" for d in (home / "projects").glob("*/sessions/" + re.sub(r"([*?[])", r"[\1]", sid)) if (d / "README.md").is_file()), None)
        if page is not None:
            title = str(_read(page.with_name("chat.json")).get("title") or "")
            known[sid] = {"id": sid, **({"title": title} if title else {}), "page": page.relative_to(home).as_posix()}
    return known[sid]


# ─── The page ───────────────────────────────────────────────────────────────

def _quiet(line: str) -> str:
    """A note's own Markdown stays, but nothing in it can load a picture, hide a link or hold HTML."""
    return re.sub(r"<(?=[A-Za-z/!?])", "&lt;", re.sub(r"\](?=[(\[:])", r"]\\", line))


def _words(row: dict[str, Any]) -> list[str]:
    lines = str(row.get("text") or "").splitlines() or [""]
    more = len(lines) - LINES_SHOWN
    if more > 0:
        lines = lines[:LINES_SHOWN]
    fence, out = False, []
    for ln in lines:
        mark = bool(tx._FENCE.match(ln))
        out.append(ln if fence or mark else _quiet(ln))
        fence ^= mark
    if fence:
        out.append("```")
    if more > 0:
        out += ["", f"(and {more} more lines)"]
    if row.get("title"):
        out = [f"**{_quiet(str(row['title']))}**", "", *out]
    return out


def _link(label: str, path: str, links: dict[str, int]) -> str:
    """The paths are long, so they stand at the end of the page: it also reads well as plain text."""
    from axon.session.guide import md
    return f"[{md(label)}][{links.setdefault(quote(path), len(links) + 1)}]"


def day(row: dict[str, Any]) -> str:
    saved = str(row.get("saved") or "")[:10]
    with contextlib.suppress(ValueError):
        t = datetime.fromisoformat(saved)
        return f"{t.day} {t:%b %Y}"
    return saved


def _item(row: dict[str, Any], links: dict[str, int]) -> list[str]:
    words = _words(row)
    chat, file = row.get("chat") or {}, str(row.get("file") or "")
    said = (day(row) + (f", {row['by']}" if row.get("by") else "")
            + (f", in the chat {_link(chat.get('title') or chat['id'], chat['page'], links)}" if chat.get("page") else "")
            + f" · {_link(Path(file).name, file, links)}" + (" in the repository" if row.get("in_repository") else ""))
    if len(words) == 1:
        return [f"- {words[0]}  ", f"  {said}"]                 # two spaces: a new line inside the item
    return [f"- {words[0]}", *(f"  {ln}".rstrip() for ln in words[1:]), "", f"  {said}"]


def _group(rows: list[dict[str, Any]], links: dict[str, int]) -> list[str]:
    out: list[str] = []
    for kind in dict.fromkeys((*KINDS.values(), *(str(r.get("kind")) for r in rows))):
        mine = [r for r in rows if r.get("kind") == kind]
        if mine:
            out += ["", f"### {kind}", *(ln for r in mine for ln in ("", *_item(r, links)))]
    return out


def render(data: dict[str, Any]) -> str:
    from axon.session.guide import code, md
    n = data["count"]
    links: dict[str, int] = {}
    out = ["# What Axon remembers", "",
           f"{n} {'memory' if n == 1 else 'memories'}, newest first. Axon writes this page again whenever one changes, so change them with `/memory` "
           "or in the file named under each, not here. A deleted memory can be brought back (`/memory restore`); "
           "`/memory forget <words> --purge` erases it for good.", "", "`memories.json` is the same list for programs."]
    if not n:
        out[2] = ("Nothing yet. Tell Axon what holds from now on (\"always run the tests with make test\"), start a line with `#`, "
                  "or use `/memory add`.")
    if data["every_project"]:
        out += ["", "## In every project", *_group(data["every_project"], links)]
    for p in data["projects"]:
        out += ["", f"## {md(p['name'])}", "", code(p["folder"]), *_group(p["memories"], links)]
    if data["subagents"]:
        out += ["", "## What your subagents noted for themselves", ""]
        out += [f"- {md(a['agent'])}: {_link(Path(a['file']).name, a['file'], links)}, changed {a['changed']}" for a in data["subagents"]]
    return "\n".join([*out, "", "---", "", _FOOT, "", *(f"[{i}]: {path}" for path, i in links.items())]).rstrip() + "\n"
