"""Erase a statement for good: from the notes, the database and every copy Axon keeps of them.

``forget`` takes a statement out of memory and leaves a copy in the trash. This goes further and cannot be undone. What it
cannot reach is reported, not hidden: chat transcripts, git history, backups of the computer, and what a provider was sent."""
from __future__ import annotations

import contextlib
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from axon.features import memory_files as mf
from axon.memory import text as tx
from axon.memory.store import NOTE_SCOPES, Store

ERASED = "[erased]"
MAX_SCAN = 64_000_000


@dataclass
class Report:
    facts: int = 0                                     # rows removed from the database, with all their versions
    files: int = 0                                     # copies changed or removed
    failed: list[str] = field(default_factory=list)    # could not be changed: still holds the text
    remains: list[str] = field(default_factory=list)   # chat transcripts and logs that still hold it
    longer: list[str] = field(default_factory=list)    # live notes where the words are part of another statement: left alone
    log_emptied: bool = True

    @property
    def complete(self) -> bool:
        return self.log_emptied and not self.failed

    def lines(self) -> list[str]:
        out = [f"Erased from memory: {self.facts} fact{'s' if self.facts != 1 else ''}, {self.files} stored cop{'ies' if self.files != 1 else 'y'}."]
        if not self.log_emptied:
            out.append("Not finished: another Axon process is reading the memory database, so its log file may still hold the text. Close other Axon windows and run this again.")
        out += [f"Could not change: {p}" for p in self.failed]
        if self.longer:
            out.append("Left alone, because the words are part of another statement there: " + ", ".join(self.longer) + ". Erase that statement too if it should go.")
        if self.remains:
            shown = ", ".join(self.remains[:5]) + (f" and {len(self.remains) - 5} more" if len(self.remains) > 5 else "")
            out.append(f"Chats and logs still hold it: {shown}. Delete those chats to remove it there.")
        out.append("Axon cannot erase it from git history, from backups of this computer, or from what was already sent to a model provider.")
        return out


def _pattern(text: str) -> re.Pattern[str] | None:
    """Matches the statement in any layout, and its beginning where a copy was cut short with an ellipsis."""
    ws = tx.one_line(text).rstrip(".! ").split(" ")
    if not ws or not ws[0]:
        return None
    gap = r"[\s>*-]+"
    whole = r"(?<!\w)" + gap.join(re.escape(w) for w in ws) + r"(?!\w)[.!]?"
    cut = [gap.join(re.escape(w) for w in ws[:n]) + r"[\s>*-]*[^\s\u2026]{0,80}(?:\u2026|\.\.\.)" for n in range(min(len(ws) - 1, 40), 2, -1)]
    return re.compile("|".join([whole, *cut]), re.IGNORECASE)


class _Wiper:
    def __init__(self, texts: Iterable[str]) -> None:
        self.texts = sorted({t for t in texts if t.strip()}, key=len, reverse=True)
        self.norms = {tx.norm(t) for t in self.texts} - {""}
        self.rx = [p for p in map(_pattern, self.texts) if p]
        self.slugs = {s for t in self.texts if len(s := mf.slugify(mf.derive_description(t)[:80])) >= 8}

    def text(self, s: str) -> str:
        for rx in self.rx:
            s = rx.sub(ERASED, s)
        return s

    def value(self, v: Any) -> Any:
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, list):
            return [self.value(x) for x in v]
        return {self.text(k): self.value(x) for k, x in v.items()} if isinstance(v, dict) else v

    def file_text(self, name: str, raw: str) -> str:
        if name.endswith((".json", ".jsonl")):
            try:
                if name.endswith(".json"):
                    old = json.loads(raw)
                    new = self.value(old)
                    return raw if new == old else json.dumps(new, ensure_ascii=False, indent=1)
                out = []
                for ln in raw.splitlines():
                    old = json.loads(ln) if ln.strip() else None
                    new = self.value(old)
                    out.append(ln if new == old else json.dumps(new, ensure_ascii=False))
                return raw if out == raw.splitlines() else "\n".join(out) + "\n"
            except ValueError:
                pass
        return self.text(raw)

    def named_after(self, name: str) -> bool:
        """The file is called what the statement says, exactly: a stored copy is ``<time>~<what>~<note>`` or ``<time>-<note>``."""
        parts = re.split(r"~|__", re.sub(r"\.(?:md|jsonl?)$", "", name.lower()))
        return any(re.sub(r"^\d{8}-\d{6}(?:-\d{1,3})?-", "", part) in self.slugs for part in parts)


def _live(folder: Path, w: _Wiper, rep: Report) -> None:
    """The notes in use: the erased statements are gone from them already. Titles, descriptions and index lines may still
    quote one. Other statements are never cut, and no note is removed here: what is left is reported."""
    for p in sorted(folder.glob("*.md")) if folder.is_dir() and not folder.is_symlink() else []:
        try:
            raw = p.read_text(encoding="utf-8")
            head, sep, body = raw.partition("\n---\n") if raw.startswith("---\n") else ("", "", raw)
            if p.name == mf.INDEX:
                new = w.text(raw)
            else:
                body = "\n".join(w.text(ln) if ln.startswith("# ") else ln for ln in body.split("\n"))
                new = w.text(head) + sep + body
                if w.text(body) != body:
                    rep.longer.append(p.name)
            if w.named_after(p.name):
                rep.failed.append(f"{p} (its name still says it)")
            if new != raw:
                from axon.session.store import atomic_write_text
                atomic_write_text(p, new)
                rep.files += 1
        except (OSError, UnicodeDecodeError):
            rep.failed.append(str(p))


def _sweep(root: Path, w: _Wiper, rep: Report, within: Path) -> None:
    """Every stored copy at or below ``root`` without the text; one that is named after the statement goes as a whole."""
    if root.is_symlink() or not root.exists() or not root.resolve().is_relative_to(within.resolve()):
        return
    for p in sorted(root.rglob("*"), key=lambda q: len(q.parts), reverse=True) if root.is_dir() else [root]:
        try:
            if p.is_symlink():
                continue
            if w.named_after(p.name):
                shutil.rmtree(p) if p.is_dir() else p.unlink()
                rep.files += 1
            elif p.is_file():
                raw = p.read_bytes().decode("utf-8", "surrogateescape")
                new = w.file_text(p.name, raw)
                if new != raw:
                    from axon.session.store import atomic_write_text
                    if "\udc80" <= max(new, default="") <= "\udcff":
                        p.write_bytes(new.encode("utf-8", "surrogateescape"))
                    else:
                        atomic_write_text(p, new)
                    rep.files += 1
        except FileNotFoundError:
            continue
        except OSError:
            rep.failed.append(str(p))


def matches(st: Store, ws: Path, query: str) -> list[Any]:
    """Facts of any status, visible here, that contain ``query``: also the ones already forgotten or replaced."""
    q = tx.norm(query)
    ids = list(st.visible(ws))
    if len(q) < 3 or not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = st.db.all(f"SELECT f.*, s.kind AS scope FROM facts f JOIN scopes s ON s.id=f.scope_id WHERE f.scope_id IN ({marks}) ORDER BY f.id", ids)
    old = {r["fact_id"] for r in st.db.all(f"SELECT v.fact_id, v.text FROM fact_versions v JOIN facts f ON f.id=v.fact_id WHERE f.scope_id IN ({marks})", ids) if q in tx.norm(r["text"])}
    return [r for r in rows if q in r["norm"] or r["id"] in old]


def erase(st: Store, ws: Path, fact_ids: Iterable[int], also: Iterable[str] = ()) -> Report:
    """Erase these facts, everything in their history, and the statements ``also`` (lines of instruction files).
    The caller has asked the person. A keyed fingerprint stays behind, so that no automatic writer saves it again."""
    from axon import storage
    from axon.memory import edit, importer
    ws, rep = Path(ws), Report()
    with st.writing():
        scopes = st.visible(ws)
        ids = st.chain(fact_ids, scopes)
        rows = [r for i in sorted(ids) if (r := st.fact(i, scopes)) is not None]
        extra = [t for t in also if t.strip()]
        texts = {r["text"] for r in rows} | set(extra)
        for i in ids:
            texts |= {v["text"] for v in st.versions(i, scopes)} | {q["quote"] for q in st.db.all("SELECT quote FROM sources WHERE fact_id=?", (i,))}
        w = _Wiper(texts)
        if not w.rx:
            return rep
        for r in rows:                                                      # the live notes first, the ordinary way
            if r["status"] == "active" and r["file"]:
                edit.change(ws, scopes[r["scope_id"]], r["file"], drop=[r["text"]], note="erased")
        with st.db.tx() as c:
            for sid in {r["scope_id"] for r in rows} or ({st.note_scope(ws, "project")} if extra else set()):
                for t in w.texts:
                    st.bury(sid, t, "erased", "user (erase)")
            for i in ids:
                st._index(i)
                c.execute("DELETE FROM retrieval_log WHERE fact_id=?", (i,))
                c.execute("DELETE FROM facts WHERE id=?", (i,))                # versions, sources and vectors go with it
            for table, cols in (("proposals", ("old_text", "new_text", "reason", "evidence")), ("outbox", ("text", "note", "who"))):
                for p in st.db.all(f"SELECT * FROM {table}"):
                    if p["scope_id"] in scopes and (table == "proposals" and p["fact_id"] in ids or any(p[k] and w.text(p[k]) != p[k] for k in cols)):
                        c.execute(f"DELETE FROM {table} WHERE id=?", (p["id"],))
            for f in st.db.all("SELECT id, scope_id, text, reason FROM facts"):        # another fact that repeats the words keeps the rest
                if f["scope_id"] in scopes and w.text(f["reason"]) != f["reason"]:
                    c.execute("UPDATE facts SET reason='' WHERE id=?", (f["id"],))
            st.db.bump()
        rep.facts = len(ids)
        kinds = {scopes[r["scope_id"]] for r in rows} | ({"project", "global"} if extra else set())
        home, project = storage.axon_home(), storage.project_dir(ws, create=False)
        roots = [project / n for n in ("memory-trash", "memory-history", "dreams", "library/memory", "library/instructions")]
        roots += (home / "exports").glob("memory-*.json")
        if "global" in kinds:                                               # any project may hold a copy of a global note
            roots += [home / "memory-trash", home / "memory-history", *(home / "projects").glob("*/library/memory")]
        roots += [d for sid, k in scopes.items() if k in kinds for d in importer.backup_root().glob(f"*-{k}-{sid}*")]
        folders = {k: st.folder(ws, k) for k in NOTE_SCOPES if k in kinds}
        for root in dict.fromkeys(roots):
            _sweep(root, w, rep, home)
        for folder in folders.values():
            _live(folder, w, rep)
        for kind, folder in folders.items():                                # a description or a title may have quoted it
            st._sync_folder(ws, kind, st.note_scope(ws, kind), folder)
        for i in [r["id"] for r in st.db.all("SELECT id, scope_id, text FROM facts WHERE status<>'active'") if r["scope_id"] in scopes and w.text(r["text"]) != r["text"]]:
            with st.db.tx() as c:
                st._index(i)
                c.execute("DELETE FROM facts WHERE id=?", (i,))
        with st.db.tx() as c:
            for v in st.db.all("SELECT v.rowid AS rid, v.text, f.scope_id, f.text AS now FROM fact_versions v JOIN facts f ON f.id=v.fact_id"):
                if v["scope_id"] in scopes and v["text"] != v["now"] and w.text(v["text"]) != v["text"]:
                    c.execute("UPDATE fact_versions SET text=? WHERE rowid=?", (w.text(v["text"]), v["rid"]))
        rep.log_emptied = st.db.scrub()
    rep.remains = still_there(ws, w)
    return rep


def still_there(ws: Path, w: _Wiper) -> list[str]:
    """Files of this project and of the Axon home itself, outside memory, that hold the text (chats, prompt history, logs)."""
    from axon import storage
    home, project = storage.axon_home(), storage.project_dir(ws, create=False)
    out = []
    files = [p for p in home.glob("*") if p.is_file()] + (list(project.rglob("*")) if project.is_dir() else [])
    for p in files:
        with contextlib.suppress(OSError):
            if p.is_file() and not p.name.startswith(("memory.db", "memory.lock", ".env")) and p.stat().st_size <= MAX_SCAN:
                raw = p.read_bytes().decode("utf-8", "replace")
                if w.file_text(p.name, raw) != raw:
                    out.append(str(p.relative_to(home)) if p.is_relative_to(home) else str(p))
    return sorted(out)
