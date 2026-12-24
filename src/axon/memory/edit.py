"""Changing single statements of a note: add, replace or take out bullets, leaving everything else as it was written."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from axon.agent.memory import split_frontmatter
from axon.features import memory_files as mf
from axon.memory import text as tx
from axon.memory.store import Store, Who, lock, read_note


def _put_line(old: tx.Unit, text: str, lines: list[str]) -> list[str]:
    if not old.bullet:
        return text.splitlines()
    head = lines[old.first][: len(lines[old.first]) - len(lines[old.first].lstrip())]
    mark = lines[old.first].strip().split(" ", 1)[0]
    return [f"{head}{mark} {tx.one_line(text)}"]


def change(ws: Path, scope: str, file: str, *, drop: Iterable[str] = (), replace: dict[str, str] | None = None, add: Iterable[str] = (),
           title: str = "", type_: str = "project", description: str = "", who: Who | None = None, note: str = "", heading: bool = False) -> mf.WriteResult | None:
    """Rewrite one note: ``drop`` and the keys of ``replace`` are compared by :func:`text.norm`. A note left without
    statements is deleted (to the trash). ``heading``: a new note starts with its title. None: there was nothing to change."""
    with lock():
        path = mf.scope_dir(ws, scope) / file
        mem = mf.parse_memory(path, scope) if path.is_file() else None
        body = mem.body if mem else ""
        gone, swap = {tx.norm(t) for t in drop}, {tx.norm(k): v for k, v in (replace or {}).items()}
        lines, hit = body.splitlines(), False
        for u in reversed(tx.units(body)):
            n = tx.norm(u.text)
            if n in swap:
                lines[u.first:u.last + 1] = _put_line(u, swap.pop(n), lines)
                hit = True
            elif n in gone:
                del lines[u.first:u.last + 1]
                hit = True
        new = [tx.one_line(t) for t in add]
        if not hit and not new:
            return None
        while lines and not lines[-1].strip():
            lines.pop()
        if new and lines and not (tx.units(body) and tx.units(body)[-1].bullet):
            lines.append("")
        text = "\n".join(lines + [f"- {t}" for t in new]).strip("\n")
        if mem is not None and not tx.units(text):
            mf.delete_memory(ws, mem)
            return None
        if mem is not None:
            top = re.match(r"\s*(#\s[^\n]*)", split_frontmatter(mem.path.read_text(encoding="utf-8", errors="replace"))[1])
            if top and not text.startswith("# "):            # the parsed text comes without the note's own heading
                text = f"{top.group(1)}\n\n{text}"
            derived = mem.description == mf.derive_description(mem.body)
            return mf.write_memory(ws, scope, name=mem.name, body=text, description=mf.derive_description(text) if derived else mem.description,
                                   type_=mem.type, file=file, created=mem.created, extra=mem.meta, who=who, note=note)
        if heading and title:
            text = f"# {title}\n\n{text}"
        return mf.write_memory(ws, scope, name=title or Path(file).stem, body=text, description=description, type_=type_, file=file, who=who, note=note)


def settle_contradictions(st: Store, ws: Path, scope: str, file: str, before: str | None, text: str, who: Who) -> list[str]:
    """A person wrote ``text`` into ``file``: take the statements it contradicts out of the scope's other notes.
    Only for a small change: a note with many new statements is a document, not a correction."""
    was = {tx.norm(u.text) for u in tx.units(read_note(before, file).body)} if before else set()
    new = [u.text for u in tx.units(read_note(text, file).body) if tx.norm(u.text) not in was]
    if not new or len(new) > 3:
        return []
    out: list[str] = []
    sid, seen = st.note_scope(ws, scope), set()
    for t in new:
        cl = tx.claim(t)
        for f in st.near(sid, cl):
            why = tx.contradicts(cl, tx.claim(f["text"])) if f["id"] not in seen and (f["file"] != file or f["held"]) else ""
            if not why:
                continue
            seen.add(f["id"])
            mine = Who(who.origin, who.trust, who.actor, who.session, forgets=False)
            if f["held"]:                                               # no file says it any more
                st.let_go(f, None, mine, why)
            else:
                change(ws, scope, f["file"], drop=[f["text"]], who=mine, note=f"replaced by {file}")
            st.link_superseded(ws, scope, [f["id"]], t, why)
            out.append(tx.one_line(f["text"])[:100])
    return out
