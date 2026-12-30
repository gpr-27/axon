"""Erase a statement for good: from the notes, the database and every copy Axon keeps of them.

``forget`` takes a statement out of memory and leaves a copy in the trash. This goes further and cannot be undone. It takes
out whole statements only: a bullet, a paragraph, a line, a title or a description that says exactly this. Where the words
are part of something longer, that stays and is named in the report, and so is everything this cannot reach or did not
check: chats, git history, backups of the computer, and what a provider was sent."""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

from axon.features import memory_files as mf
from axon.memory import text as tx
from axon.memory.store import NOTE_SCOPES, Store

ERASED = "[erased]"
MAX_SCAN = 64_000_000                                  # a bigger file is named as not checked
CHECK_S = 20.0                                         # for looking through chats; what is left then is counted as not checked
CUT_LEAST = 20                                         # a copy cut short with an ellipsis is only recognised with this many characters


@dataclass
class Report:
    facts: int = 0                                     # rows removed from the database, with all their versions
    files: int = 0                                     # copies changed or removed
    failed: list[str] = field(default_factory=list)    # could not be changed: still holds the text
    remains: list[str] = field(default_factory=list)   # other files that still hold it (chats, logs, prompts, notes of other projects)
    longer: list[str] = field(default_factory=list)    # live notes where the words are part of another statement: left alone
    near: list[str] = field(default_factory=list)      # stored copies of notes, the same
    unread: list[str] = field(default_factory=list)    # note folders the database could not read in, and why
    checked: int = 0                                   # files looked through for what remains
    unchecked: list[str] = field(default_factory=list)
    log_emptied: bool = True

    @property
    def complete(self) -> bool:
        return self.log_emptied and not self.failed and not self.unread

    def lines(self) -> list[str]:
        out = [f"Erased from memory: {self.facts} fact{'s' if self.facts != 1 else ''}, {self.files} stored cop{'ies' if self.files != 1 else 'y'}."]
        if not self.log_emptied:
            out.append("Not finished: another Axon process is reading the memory database, so its log file may still hold the text. Close other Axon windows and run this again.")
        out += [f"Could not change: {p}" for p in self.failed]
        out += [f"Not in the database, so only its notes as they are now were searched: {p}" for p in self.unread]
        if self.longer:
            out.append("Left alone, because the words are part of another statement there: " + _some(self.longer) + ". Erase that statement too if it should go.")
        if self.near:
            out.append("Stored copies where the words are part of another statement, also left alone: " + _some(self.near) + ".")
        if self.remains:
            out.append(f"Still in these files, which this does not change (chats, logs, prompts, other notes): {_some(self.remains)}. Delete them to remove it there.")
        out.append(f"Looked through {self.checked} other files in the Axon folder, of all projects."
                   + (f" Not checked: {_some(self.unchecked)}." if self.unchecked else ""))
        out.append("Axon cannot erase it from git history, from backups of this computer, or from what was already sent to a model provider.")
        return out


def _some(names: list[str], n: int = 5) -> str:
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def _words_of(text: str) -> str:
    """A pattern for the statement's words in any layout, also inside JSON, where signs and other scripts can be escaped."""
    def one(w: str) -> str:
        forms = dict.fromkeys((w, json.dumps(w)[1:-1], json.dumps(w, ensure_ascii=False)[1:-1]))
        return "(?:" + "|".join(map(re.escape, forms)) + ")"
    words = tx.one_line(text).rstrip(".! ").split(" ")
    return r"(?<![\w+#])" + r"(?:[\s>*-]|\\[nt])+".join(map(one, words)) + r"(?![\w+#])" if words[0] else ""


class _Wiper:
    def __init__(self, texts: Iterable[str]) -> None:
        self.texts = sorted({t for t in texts if t.strip()}, key=len, reverse=True)
        self.norms = {form for t in self.texts for n in [tx.norm(t)] if n for form in (n, n.rstrip(".!") or n, n.rstrip(".!") + ".")}
        found = [w for w in map(_words_of, self.texts) if w]
        self.rx = re.compile("|".join(found), re.IGNORECASE) if found else None
        self.slugs = {s for t in self.texts if len(s := mf.slugify(mf.derive_description(t)[:80])) >= 8}

    def mentions(self, s: str) -> bool:
        """The words are in there, in whatever it says around them."""
        return bool(self.rx and self.rx.search(s))

    def is_it(self, s: str) -> bool:
        """This piece of text says exactly the statement, or is its beginning, cut short by Axon with an ellipsis."""
        n = tx.norm(re.sub(r"^\s*(?:>\s*)*(?:[-*+]\s+|\d{1,3}[.)]\s+|#{1,6}\s+)?", "", s))
        if n in self.norms:
            return True
        m = re.fullmatch(r"(.+?)\s*(?:\u2026|\.\.\.)", n)
        return bool(m and len(m.group(1)) >= CUT_LEAST and any(x.startswith(m.group(1)) for x in self.norms))

    def _line(self, line: str) -> str | None:
        """An index line, a heading or a plain line. None: it goes."""
        if m := mf._POINTER.match(line):
            title, desc = m.group(1), m.group(3)
            if self.is_it(title) or self.is_it(desc):
                return f"- [{ERASED if self.is_it(title) else title}]({m.group(2)})" + (f" \u2014 {ERASED if self.is_it(desc) else desc}" if desc else "")
            return line
        if not self.is_it(line):
            return line
        return line[:line.index("#")] + "# " + ERASED if line.lstrip().startswith("#") else None

    def lines(self, s: str) -> str:
        out = [self._line(ln) for ln in s.split("\n")]
        return "\n".join(ln for ln in out if ln is not None)

    def head(self, head: str) -> str:
        out = []
        for ln in head.split("\n"):
            name, colon, value = ln.partition(":")
            out.append(f"{name}: {ERASED}" if colon and self.is_it(value.strip().strip("'\"")) else ln)
        return "\n".join(out)

    def text(self, s: str) -> str:
        """A note, or any other text, without the statement. A single line that is the statement becomes ``[erased]``."""
        if "\n" not in s.strip():
            return ERASED if self.is_it(s) else s
        head, sep, body = s.partition("\n---\n") if s.startswith("---\n") else ("", "", s)
        lines = body.split("\n")
        for u in reversed(tx.units(body)):
            if self.is_it(u.text):
                del lines[u.first:u.last + 1]
        return self.head(head) + sep + self.lines("\n".join(lines))

    def value(self, v: Any) -> Any:
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, list):
            return [self.value(x) for x in v]
        return {(ERASED if self.is_it(k) else k): self.value(x) for k, x in v.items()} if isinstance(v, dict) else v

    def file_text(self, name: str, raw: str) -> str:
        if not name.endswith((".json", ".jsonl")):
            return self.text(raw) if "\n" in raw.strip() else ("" if self.is_it(raw) else raw)
        with contextlib.suppress(ValueError):                              # not JSON after all: handled as text below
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
        return self.lines(raw)

    def named_after(self, name: str) -> bool:
        """The file is called what the statement says: a stored copy is ``<time>~<what>~<note>`` or ``<time>-<note>``."""
        parts = re.split(r"~|__", re.sub(r"\.(?:md|jsonl?)$", "", name.lower()))
        return any(re.sub(r"^\d{8}-\d{6}(?:-\d{1,3})?-", "", part) in self.slugs for part in parts)


def _says_nothing(name: str, text: str) -> bool:
    """No statement is left in this copy of a note (or in any version its history holds)."""
    if name.endswith(".md"):
        body = text.partition("\n---\n")[2] if text.startswith("---\n") else text
        return not tx.units(body)
    if name.endswith(".jsonl"):
        with contextlib.suppress(ValueError, AttributeError, TypeError):   # not a history file: it stays
            versions = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
            return all("text" in v and _says_nothing("x.md", v["text"] or "") for v in versions)
    return False


def _live(folder: Path, w: _Wiper, rep: Report, links: bool = True) -> None:
    """The notes in use: the erased statements are gone from them already. Titles, descriptions and index lines may still
    be one. No note is removed and no other statement changed here: what is left is reported."""
    for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        try:
            if p.is_symlink() or (not links and mf.is_link(p)):
                rep.failed.append(f"{p} (a link: not changed)")
                continue
            raw = p.read_text(encoding="utf-8")
            if p.name == mf.INDEX:
                new = "\n".join(ln if (got := w._line(ln)) is None else got for ln in raw.split("\n"))
            else:
                head, sep, body = raw.partition("\n---\n") if raw.startswith("---\n") else ("", "", raw)
                new = w.head(head) + sep + "\n".join((w._line(ln) or ln) if ln.startswith("# ") else ln for ln in body.split("\n"))
            if w.mentions("\n".join(ln for ln in new.split("\n") if not mf.index_pointer(ln))):          # a pointer only repeats its note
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
    """Every stored copy at or below ``root`` without the statement. A copy that said nothing else goes as a whole."""
    from axon.session.store import atomic_write_text
    if root.is_symlink() or not root.exists() or not root.resolve().is_relative_to(within.resolve()):
        return
    for p in sorted(root.rglob("*"), key=lambda q: len(q.parts), reverse=True) if root.is_dir() else [root]:
        try:
            if p.is_symlink():
                continue
            if p.is_dir():
                if w.named_after(p.name) and not any(p.iterdir()):
                    p.rmdir()
                continue
            raw = p.read_bytes().decode("utf-8", "surrogateescape")
            new = w.file_text(p.name, raw)
            if new != raw:
                if _says_nothing(p.name, new):
                    p.unlink()
                elif any("\udc80" <= ch <= "\udcff" for ch in new):
                    p.write_bytes(new.encode("utf-8", "surrogateescape"))
                else:
                    atomic_write_text(p, new)
                rep.files += 1
            if p.exists() and w.named_after(p.name):
                rep.failed.append(f"{p} (its name still says it)")
            elif p.exists() and w.mentions(new):
                rep.near.append(str(p.relative_to(within)))
        except FileNotFoundError:
            continue
        except OSError:
            rep.failed.append(str(p))


def unread(st: Store, ws: Path) -> list[str]:
    """Folders of notes seen from here that the database could not read in, and why. Their facts are not in :func:`matches`."""
    out = []
    for kind in NOTE_SCOPES:
        if st.plain(ws, kind) and mf.memory_files(st.folder(ws, kind)):
            why = st.db.one("SELECT problem FROM scopes WHERE key=?", (st._folder_key(st.folder(ws, kind)),))
            out.append(f"{st.folder(ws, kind)} ({why['problem'] if why and why['problem'] else 'not read in yet'})")
    return out


def matches(st: Store, ws: Path, query: str) -> list[Any]:
    """Facts of any status, visible here, that contain ``query``: also the ones already forgotten or replaced."""
    q = " ".join(tx.atoms(query))
    ids = list(st.visible(ws))
    if len(q) < 3 or not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = st.db.all(f"SELECT f.*, s.kind AS scope FROM facts f JOIN scopes s ON s.id=f.scope_id WHERE f.scope_id IN ({marks}) ORDER BY f.id", ids)
    old = {r["fact_id"] for r in st.db.all(f"SELECT v.fact_id, v.text FROM fact_versions v JOIN facts f ON f.id=v.fact_id WHERE f.scope_id IN ({marks})", ids) if q in " ".join(tx.atoms(r["text"]))}
    found = [r for r in rows if q in " ".join(tx.atoms(r["text"])) or r["id"] in old]
    exact = [r for r in found if tx.norm(r["text"]).rstrip(".!") == tx.norm(query).rstrip(".!")]
    return exact or found                      # the whole statement was given: not the longer ones that contain its words


def erase(st: Store, ws: Path, fact_ids: Iterable[int], also: Iterable[str] = ()) -> Report:
    """Erase these facts, everything in their history, and the statements ``also`` (lines of instruction files).
    The caller has asked the person. A keyed fingerprint stays behind, so that no automatic writer saves it again."""
    from axon import storage
    from axon.features import memory_page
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
        rep.unread = unread(st, ws)
        if not w.rx:
            return rep
        for r in rows:                                                      # the live notes first, the ordinary way
            if r["status"] == "active" and r["file"] and r["held"] != "kept":
                edit.change(ws, scopes[r["scope_id"]], r["file"], drop=[r["text"]], note="erased")
        with st.db.tx() as c:
            for sid in {r["scope_id"] for r in rows} or ({st.note_scope(ws, "project")} if extra else set()):
                for t in w.texts:
                    st.bury(sid, t, "erased", "user (erase)")
            for i in ids:
                st._index(i)
                c.execute("DELETE FROM retrieval_log WHERE fact_id=?", (i,))
                c.execute("DELETE FROM facts WHERE id=?", (i,))                # versions, sources and vectors go with it
            for p in st.db.all("SELECT * FROM proposals"):
                if p["scope_id"] in scopes:
                    if p["fact_id"] in ids or w.is_it(p["old_text"]) or w.is_it(p["new_text"]):
                        c.execute("DELETE FROM proposals WHERE id=?", (p["id"],))
                    elif w.mentions(p["reason"]) or w.mentions(p["evidence"]):          # Axon's own remarks, not a statement
                        c.execute("UPDATE proposals SET reason='', evidence='' WHERE id=?", (p["id"],))
            for q in st.db.all("SELECT q.id, q.quote, f.scope_id FROM sources q JOIN facts f ON f.id=q.fact_id WHERE q.quote<>''"):
                if q["scope_id"] in scopes and w.mentions(q["quote"]):                  # one message can be the source of several facts
                    c.execute("UPDATE sources SET quote='' WHERE id=?", (q["id"],))
            st.db.removed()
            st.db.bump()
        rep.facts = len(ids)
        kinds = {scopes[r["scope_id"]] for r in rows} | ({"project", "global"} if extra else set())
        home, project = storage.axon_home(), storage.project_dir(ws, create=False)
        roots = [project / n for n in ("memory-trash", "memory-history", "dreams", "library/memory", "library/instructions")]
        roots += (home / "exports").glob("memory-*.json")
        if "global" in kinds:                                               # any project may hold a copy of a global note
            roots += [home / "memory-trash", home / "memory-history", *(home / "projects").glob("*/library/memory")]
        roots += [d for sid, k in scopes.items() if k in kinds for d in importer.backups(k, sid)]
        folders = {k: st.folder(ws, k) for k in NOTE_SCOPES if k in kinds}
        for root in dict.fromkeys(roots):
            _sweep(root, w, rep, home)
        for kind, folder in folders.items():
            if kind == "repo" and mf.leads_out(folder):
                rep.failed.append(f"{folder} (a link to somewhere outside this repository: not read and not changed)")
            else:
                _live(folder, w, rep, links=kind != "repo")
        for kind, folder in folders.items():                                # a description or a title may have quoted it
            st._sync_folder(ws, kind, st.note_scope(ws, kind), folder)
        with st.db.tx() as c:
            for f in st.db.all("SELECT id, scope_id, text FROM facts WHERE status<>'active'"):
                if f["scope_id"] in scopes and tx.norm(f["text"]) in w.norms:
                    st._index(f["id"])
                    c.execute("DELETE FROM facts WHERE id=?", (f["id"],))
            for v in st.db.all("SELECT v.rowid AS rid, v.text, f.scope_id FROM fact_versions v JOIN facts f ON f.id=v.fact_id WHERE v.text<>f.text"):
                if v["scope_id"] in scopes and tx.norm(v["text"]) in w.norms:
                    c.execute("UPDATE fact_versions SET text=? WHERE rowid=?", (ERASED, v["rid"]))
        rep.log_emptied = st.db.scrub()
    memory_page.refresh(ws)
    _look_around(home, w, rep, [*roots, *folders.values()])
    return rep


_NOT_TEXT = (".db", ".db-wal", ".db-shm", ".lock", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".zip", ".gz", ".whl", ".so", ".dylib", ".pyc", ".woff2")


def _others(home: Path, swept: list[Path]) -> Iterator[Path]:
    """Files of the Axon home that can hold words somebody typed: chats of every project, pastes, logs, prompts."""
    skip = {str(r) for r in swept} | {str(home / n) for n in ("bin", "plugins", "wt", "cache", "browser_profile")}
    for folder, dirs, files in os.walk(home):
        dirs[:] = sorted(d for d in dirs if str(Path(folder) / d) not in skip and not (Path(folder) / d).is_symlink() and d not in (".git", "node_modules"))
        for n in sorted(files):
            if not n.startswith(("memory.db", "memory.lock", ".env")) and not n.endswith(_NOT_TEXT):
                yield Path(folder) / n


def _look_around(home: Path, w: _Wiper, rep: Report, swept: list[Path]) -> None:
    """Which files outside memory still hold the words, in every project. They are named, never changed."""
    end, late = time.monotonic() + CHECK_S, 0
    for p in _others(home, swept):
        name = str(p.relative_to(home))
        if time.monotonic() > end:
            late += 1
            continue
        try:
            if p.is_symlink() or not p.is_file():
                continue
            if p.stat().st_size > MAX_SCAN:
                rep.unchecked.append(f"{name} (too big)")
                continue
            raw = p.read_bytes().decode("utf-8", "replace")
        except OSError:
            rep.unchecked.append(f"{name} (could not be read)")
            continue
        rep.checked += 1
        if w.mentions(raw):
            rep.remains.append(name)
    if late:
        rep.unchecked.append(f"{late} more files (there was no time)")
