"""Facts and where they came from, kept in step with the Markdown notes.

A note's text on disk is the truth about *what* is remembered; the database is the truth about the rest: who said it, how
sure it is, its earlier wordings, what replaced it, and what was deleted on purpose. Both change in one step
(:meth:`Store.put`): an outbox row first, then the file and the rows together. Whatever stops half-way is finished by the
next writer. A file somebody changed outside Axon is read in as it is (:meth:`Store.sync`) and never overwritten.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from axon.memory import text as tx
from axon.memory.db import Db, StoreBusy, StoreUnavailable

__all__ = ["Store", "Who", "Decision", "StoreBusy", "StoreUnavailable", "get", "why_off"]

NOTE_SCOPES = ("global", "project", "repo")
SIMILAR = 0.6                         # a reworded copy of a deleted statement shares this much of its words
MASS_DELETE = 20                      # more notes than this gone at once is a moved folder, not a wish to forget
LOG_DAYS = 30

TOPIC_OF_TYPE = {"user": "preferences", "feedback": "conventions", "reference": "commands", "project": "facts"}
_TOPIC_FILES = {"preferences.md": "preferences", "conventions.md": "conventions", "commands.md": "commands", "project-facts.md": "facts"}
_EPISODE = re.compile(r"(?i)\b(?:yesterday|last (?:week|month|year|sprint|night)|on (?:20\d\d-\d\d|monday|tuesday|wednesday|thursday|friday)|in (?:january|february|march|april|may|june|july"
                      r"|august|september|october|november|december)|was caused by|turned out|happened|the outage|incident)\b")
_HOW = re.compile(r"(?i)`[^`]+`|^(?:run|start|build|deploy|install|to \w+,)\b|\b(?:command|script|steps?) (?:is|are)\b")
_RISK = re.compile(r"(?i)\b(?:push|force|delete|drop|remove|deploy|release|production|prod|publish|secrets?|credentials?|passwords?|customers?|commit|overwrite|migrat\w+)\b")


@dataclass(frozen=True)
class Who:
    """Who is writing, how far that is trusted (section 5.2 of the design), and what they said."""
    origin: str = "user"              # user | said | file | model | dream | repo | import
    trust: float = 1.0
    actor: str = "user (/memory)"
    session: str = ""
    quote: str = ""
    forgets: bool = True              # a statement this writer removes must not come back by itself
    said_at: float = 0.0              # when the words were said, if that was before now (an import, an old transcript)

    @property
    def automatic(self) -> bool:
        return self.trust < 1.0 and self.origin != "file"


def who_is(actor: str, session: str = "") -> Who:
    """The actor names the write history uses -> :class:`Who`."""
    a = actor.lower()
    if a.startswith("auto-capture"):
        return Who("said", 0.7, actor, session, forgets=False)
    if a.startswith("model"):
        return Who("model", 0.5, actor, session, forgets=False)
    if a.startswith("dream"):
        return Who("dream", 0.7, actor, session, forgets=False)          # a person accepted it; the text is a model's
    if a.startswith("import"):
        return Who("import", 0.4, actor, session, forgets=False)
    if a.startswith("the repository"):
        return Who("repo", 0.4, actor, session, forgets=False)
    if a.startswith("outside edit"):
        return Who("file", 0.7, actor, session)
    return Who("user", 1.0, actor, session)


@dataclass
class Decision:
    """What to do with a new statement. ``old``: the facts it repeats, extends or replaces."""
    action: str                       # add | known | fuller | supersede | propose | blocked | secret
    old: list[Any] = field(default_factory=list)
    reason: str = ""


@dataclass
class Note:
    title: str
    type: str
    description: str
    body: str


def read_note(raw: str, file: str) -> Note:
    from axon.agent.memory import split_frontmatter
    from axon.features import memory_files as mf
    meta, body = split_frontmatter(raw)
    body = body.strip("\n")
    if body.startswith("# "):
        body = re.sub(r"\A#\s+.*?(?:\n+|$)", "", body, count=1)
    typ = str(meta.get("type") or "").strip().lower() or mf._CATEGORY_TYPE.get(str(meta.get("category") or "").lower(), "project")
    return Note(str(meta.get("name") or meta.get("title") or "").strip() or Path(file).stem, typ, str(meta.get("description") or "").strip(), body.strip())


def sha(text: str | None) -> str:
    return "" if text is None else hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def disk_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def outranks(old: Any, who: Who) -> str:
    """Why ``who`` may not replace the fact ``old`` alone ('' when they may). What counts is when the words were said, not
    when they were stored: an imported note or an old transcript never replaces something said later."""
    if old["pinned"]:
        return "it is pinned"
    if who.said_at and who.said_at < old["said_at"]:
        return "it was said later"
    return "it is better trusted" if who.trust < old["trust"] else ""


def kind_of(text: str, topic: str) -> str:
    if topic == "commands" or _HOW.search(text):
        return "procedural"
    return "episodic" if _EPISODE.search(text) else "semantic"


def importance_of(text: str, topic: str) -> float:
    rule = tx.polarity(text) < 0 or bool(re.search(r"(?i)\b(?:always|must|only)\b", text)) or topic == "conventions"
    return (1.0 if _RISK.search(text) and tx.polarity(text) < 0 else 0.6) if rule else 0.5 if topic in ("commands", "preferences") else 0.2


class Store:
    def __init__(self, path: Path) -> None:
        self.db = Db(path)
        self.home = Path(path).parent
        self._expected: dict[str, tuple[str, Who]] = {}
        self._key = bytes.fromhex(self.db.meta("hmac_key"))
        self._replaying = False
        self._failed: dict[int, Any] = {}                 # folder that could not be read in -> how it looked then
        self.last_import: list[dict[str, Any]] = []

    # ── scopes ──────────────────────────────────────────────────────────────
    @staticmethod
    def folder(ws: Path, kind: str) -> Path:
        from axon.features import memory_files as mf
        d = mf._project_dir_nocreate(Path(ws)) if kind == "project" else mf.scope_dir(Path(ws), kind)
        return d if d is not None else Path(ws)

    def _folder_key(self, folder: Path) -> str:
        p = Path(os.path.realpath(folder))
        try:
            return "~/" + p.relative_to(os.path.realpath(self.home)).as_posix()
        except ValueError:
            return str(p)

    def scope_id(self, kind: str, *, folder: Path | None = None, key: str = "") -> int:
        key = key or self._folder_key(folder or Path("."))
        row = self.db.one("SELECT id FROM scopes WHERE key=?", (key,))
        if row is None:
            with self.db.tx() as c:
                c.execute("INSERT OR IGNORE INTO scopes(kind, root, key, created) VALUES(?,?,?,?)", (kind, str(folder or ""), key, time.time()))
            row = self.db.one("SELECT id FROM scopes WHERE key=?", (key,))
        return int(row[0])                                            # type: ignore[index]

    def note_scope(self, ws: Path, kind: str) -> int:
        return self.scope_id(kind, folder=self.folder(ws, kind))

    def visible(self, ws: Path, session: str = "", task: str = "", kinds: Iterable[str] = NOTE_SCOPES) -> dict[int, str]:
        """{scope id: kind} of everything a session in this workspace may see. Nothing else is ever queried."""
        out: dict[int, str] = {}
        for kind in kinds:
            key = self._folder_key(self.folder(ws, kind))
            row = self.db.one("SELECT id FROM scopes WHERE key=?", (key,))
            if row is not None:
                out.setdefault(int(row[0]), kind)
        for kind, key in (("session", f"session:{session}" if session else ""), ("task", f"task:{session}:{task}" if task else "")):
            row = self.db.one("SELECT id FROM scopes WHERE key=?", (key,)) if key else None
            if row is not None:
                out[int(row[0])] = kind
        return out

    def plain(self, ws: Path, kind: str) -> bool:
        """This folder could not be read into the database: it works as plain files, as before."""
        row = self.db.one("SELECT problem FROM scopes WHERE key=?", (self._folder_key(self.folder(ws, kind)),))
        return bool(row and row["problem"])

    def repo_on(self, ws: Path) -> bool:
        """The notes a repository brings along may be given to the model (``/memory repo off`` says no)."""
        return self.db.meta("repo_off:" + self._folder_key(Path(ws))) == ""

    def set_repo(self, ws: Path, on: bool) -> None:
        self.db.set_meta("repo_off:" + self._folder_key(Path(ws)), "" if on else "1")
        self.db.bump()

    # ── keyed hashes ────────────────────────────────────────────────────────
    def _mac(self, value: str) -> str:
        return hmac.new(self._key, value.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:24]

    # ── deleted on purpose ──────────────────────────────────────────────────
    def bury(self, scope_id: int, text: str, reason: str, actor: str) -> None:
        """Remember, without its words, that ``text`` was deleted, so that no automatic writer brings it back."""
        cl = tx.claim(text)
        if not cl.norm:
            return
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO tombstones(scope_id, exact_hmac, shingles, hard, polarity, reason, actor, ts) VALUES(?,?,?,?,?,?,?,?)",
                      (scope_id, self._mac(cl.norm), " ".join(sorted(self._mac(w) for w in tx.key(text))),
                       " ".join(sorted(self._mac(w) for w in tx.key(text) if tx.is_hard(w))), cl.polarity, reason, actor, time.time()))

    def unbury(self, scope_ids: Iterable[int], text: str) -> None:
        for t in self._graves(scope_ids, text):
            with self.db.tx() as c:
                c.execute("DELETE FROM tombstones WHERE id=?", (t["id"],))

    def _graves(self, scope_ids: Iterable[int], text: str) -> list[Any]:
        ids = list(scope_ids)
        n = tx.norm(text)
        if not ids or not n:
            return []
        exact, pol = self._mac(n), tx.polarity(text)
        mine = {self._mac(w) for w in tx.key(text)}
        hard = {self._mac(w) for w in tx.key(text) if tx.is_hard(w)}
        out = []
        for t in self.db.all(f"SELECT * FROM tombstones WHERE scope_id IN ({_marks(ids)})", ids):
            if t["exact_hmac"] == exact:
                out.append(t)
                continue
            theirs, their_hard = set(t["shingles"].split()), set(t["hard"].split())
            if t["polarity"] != pol or not mine or (hard and their_hard and not hard & their_hard):
                continue                     # another value for the same thing is news, not the deleted fact
            if len(mine & theirs) / len(mine | theirs) >= SIMILAR:
                out.append(t)
        return out

    def buried(self, ws: Path, text: str, kinds: Iterable[str] = NOTE_SCOPES) -> bool:
        return bool(self._graves(self.visible(ws, kinds=kinds), text))

    def bury_line(self, ws: Path, kind: str, text: str, reason: str = "forgotten") -> None:
        """For a line removed from an instruction file (AXON.md), which the store does not hold."""
        from axon.features import memory_history as mh
        with self.db.writing():
            self.bury(self.note_scope(ws, kind), text, reason, mh._ACTOR.get())

    def keep_out(self, ws: Path, body: str, allow: Iterable[str] = ()) -> tuple[str, int]:
        """``body`` without the statements that were deleted on purpose (for text an automatic writer produced), except
        those whose norm is in ``allow``."""
        ids = self.visible(ws)
        if not ids or not self.db.one(f"SELECT 1 FROM tombstones WHERE scope_id IN ({_marks(ids)}) LIMIT 1", list(ids)):
            return body, 0
        have = {r["norm"] for r in self.facts(ids)} | set(allow)          # said again since, by the user: allowed
        return tx.drop_units(body, {tx.norm(u.text) for u in tx.units(body) if tx.norm(u.text) not in have and self._graves(ids, u.text)})

    # ── reading ─────────────────────────────────────────────────────────────
    def facts(self, scope_ids: Iterable[int], *, status: str = "active") -> list[Any]:
        ids = list(scope_ids)
        if not ids:
            return []
        return self.db.all(f"""SELECT f.*, d.file, d.title, d.type FROM facts f LEFT JOIN documents d ON d.id=f.doc_id
            WHERE f.scope_id IN ({_marks(ids)}) AND f.status=? AND (f.valid_until IS NULL OR f.valid_until > ?) ORDER BY f.scope_id, d.file, f.position, f.id""",
                           [*ids, status, time.time()])

    # Everything that takes a fact's number also takes the scopes the caller may touch (:meth:`visible`): the numbers show
    # up in tool output and web pages, and one project must not reach another's facts with them.
    def fact(self, fact_id: int, scope_ids: Iterable[int]) -> Any | None:
        ids = list(scope_ids)
        return self.db.one(f"SELECT f.*, d.file, d.title, d.type FROM facts f LEFT JOIN documents d ON d.id=f.doc_id WHERE f.id=? AND f.scope_id IN ({_marks(ids)})",
                           (fact_id, *ids)) if ids else None

    def versions(self, fact_id: int, scope_ids: Iterable[int]) -> list[Any]:
        return self.db.all("SELECT * FROM fact_versions WHERE fact_id=? ORDER BY version", (fact_id,)) if self.fact(fact_id, scope_ids) else []

    def replaced(self, fact_id: int, scope_ids: Iterable[int]) -> list[Any]:
        """The facts this one replaced, oldest first."""
        ids = list(scope_ids)
        return self.db.all(f"SELECT * FROM facts WHERE superseded_by=? AND scope_id IN ({_marks(ids)}) ORDER BY said_at, id", (fact_id, *ids)) if ids else []

    def chain(self, fact_ids: Iterable[int], scope_ids: Iterable[int]) -> set[int]:
        """These facts and all they replaced or were replaced by, however many steps: one subject's whole history."""
        ids, seen, todo = list(scope_ids), set(), list(fact_ids)
        while todo:
            i = todo.pop()
            f = self.fact(i, ids) if i not in seen else None
            if f is None:
                continue
            seen.add(i)
            todo += [r["id"] for r in self.replaced(i, ids)] + ([f["superseded_by"]] if f["superseded_by"] else [])
        return seen

    # ── deciding ────────────────────────────────────────────────────────────
    def decide(self, ws: Path, kind: str, text: str, who: Who) -> Decision:
        """The write policy: secret, deleted on purpose, already known, contradiction, then new."""
        from axon.features import memory_files as mf
        if mf.scan_secrets(text):
            return Decision("secret", reason="looks like a secret")
        if who.automatic and self.buried(ws, text):
            return Decision("blocked", reason="you deleted this before")
        new = tx.claim(text)
        clash: list[Any] = []
        why = ""
        for f in self.facts([self.note_scope(ws, kind)]):
            old = tx.claim(f["text"])
            s = tx.same(new, old)
            if s:
                return Decision(s, [f])
            if r := tx.contradicts(new, old):
                clash.append(f)
                why = why or r
        if not clash:
            return Decision("add")
        if any(outranks(f, who) for f in clash):
            return Decision("propose", clash, why)
        return Decision("supersede", clash, why)

    # ── one change to one note ──────────────────────────────────────────────
    @contextlib.contextmanager
    def writing(self, wait_s: float | None = None) -> Iterator[None]:
        with self.db.writing(wait_s) as first:
            if first and not self._replaying and self.db.one("SELECT 1 FROM outbox LIMIT 1"):
                self._replay()
            yield

    def put(self, ws: Path, kind: str, file: str, text: str | None, who: Who, action: str, apply: Callable[[], Any], note: str = "") -> Any:
        """Make ``text`` the content of a note (None: delete it). ``apply`` writes the file, its history and the index.
        Facts and files change together or not at all."""
        with self.writing():
            folder = self.folder(ws, kind)
            sid = self.note_scope(ws, kind)
            self._sync_folder(ws, kind, sid, folder, only=file)
            if self.plain(ws, kind):
                return apply()
            with self.db.tx() as c:
                job = c.execute("INSERT INTO outbox(scope_id, file, ws, base_sha, text, who, action, note, ts) VALUES(?,?,?,?,?,?,?,?,?)",
                                (sid, file, str(ws), sha(disk_text(folder / file)), text, json.dumps(asdict(who)), action, note, time.time())).lastrowid
            try:
                with self.db.tx() as c:
                    self._ingest(sid, file, text, who, moved=note.startswith("moved"))
                    res = apply()
                    self._stamp(sid, file, folder / file)
                    c.execute("DELETE FROM outbox WHERE id=?", (job,))
                    self.db.bump()
                return res
            except BaseException:
                with contextlib.suppress(StoreUnavailable), self.db.tx() as c:
                    c.execute("DELETE FROM outbox WHERE id=?", (job,))
                raise

    def _replay(self) -> None:
        """Finish what a process that died had started."""
        from axon.features import memory_files as mf
        from axon.features import memory_history as mh
        self._replaying = True
        try:
            for r in self.db.all("SELECT o.*, s.kind, s.root FROM outbox o JOIN scopes s ON s.id=o.scope_id ORDER BY o.id"):
                path, ws = Path(r["root"]) / r["file"], Path(r["ws"])
                now = disk_text(path)
                who = Who(**json.loads(r["who"]))
                if sha(now) in (r["base_sha"], sha(r["text"])):
                    if sha(now) != r["base_sha"]:                     # the file was written, its history perhaps not
                        logged = mh.versions(ws, mh.note_key(r["kind"], r["file"]))
                        now = logged[-1].text if logged and logged[-1].action != "deleted" else None
                    with self.db.tx() as c:
                        self._ingest(r["scope_id"], r["file"], r["text"], who, moved=str(r["note"]).startswith("moved"))
                        mf._finish_write(ws, r["kind"], path, now, r["text"], r["action"], r["note"], who)
                        self._stamp(r["scope_id"], r["file"], path)
                        c.execute("DELETE FROM outbox WHERE id=?", (r["id"],))
                        self.db.bump()
                else:                                                 # edited since: the edit stays, ours goes to the trash
                    if r["text"]:
                        mf._trash_text(ws, r["kind"], r["file"], r["text"])
                    with self.db.tx() as c:
                        c.execute("DELETE FROM outbox WHERE id=?", (r["id"],))
        finally:
            self._replaying = False

    def expect(self, path: Path, text: str, who: Who) -> None:
        """The file tools are about to write this memory file themselves: credit the change to them, not to a person."""
        if len(self._expected) > 200:
            self._expected.clear()
        self._expected[os.path.realpath(path)] = (sha(text), who)

    # ── files changed outside Axon ──────────────────────────────────────────
    def sync(self, ws: Path, wait_s: float = 3.0) -> bool:
        """Take in what changed in this workspace's memory folders. False when another process kept the lock."""
        stale = [k for k in NOTE_SCOPES if self._stale(ws, k)]
        if not stale and not self.db.one("SELECT 1 FROM outbox LIMIT 1"):
            return True
        try:
            with self.writing(wait_s):
                for kind in stale:
                    folder = self.folder(ws, kind)
                    self._sync_folder(ws, kind, self.note_scope(ws, kind), folder)
        except StoreBusy:
            return False
        return True

    @staticmethod
    def _listing(folder: Path) -> dict[str, tuple[int, int]] | None:
        from axon.features.memory_files import INDEX
        try:
            with os.scandir(folder) as it:
                return {e.name: (e.stat().st_mtime_ns, e.stat().st_size) for e in it
                        if e.name.endswith(".md") and e.name != INDEX and not e.name.startswith(".") and e.is_file()}
        except OSError:
            return None

    def _stale(self, ws: Path, kind: str) -> bool:
        folder = self.folder(ws, kind)
        row = self.db.one("SELECT id, imported FROM scopes WHERE key=?", (self._folder_key(folder),))
        now = self._listing(folder)
        if row is None or row["imported"] is None:
            return bool(now) and (row is None or self._failed.get(row["id"]) != now)
        return (now or {}) != {d["file"]: (d["mtime"], d["size"]) for d in self.db.all("SELECT file, mtime, size FROM documents WHERE scope_id=?", (row["id"],))}

    def _sync_folder(self, ws: Path, kind: str, sid: int, folder: Path, only: str = "") -> None:
        now = self._listing(folder)
        row = self.db.one("SELECT imported FROM scopes WHERE id=?", (sid,))
        if row is not None and row["imported"] is None:
            from axon.memory import importer
            if sid not in self._failed or self._failed[sid] != now:
                if importer.first_use(self, ws, kind, sid, folder)["problem"]:
                    self._failed[sid] = now
            return
        known = {d["file"]: (d["mtime"], d["size"]) for d in self.db.all("SELECT file, mtime, size FROM documents WHERE scope_id=?", (sid,))}
        files = now or {}
        changed = [f for f in files if files[f] != known.get(f) and (not only or f == only)]
        gone = [f for f in known if f not in files and (not only or f == only)]
        if not changed and not gone:
            return
        mass = now is None or len(gone) > MASS_DELETE
        with self.db.tx():
            for f in changed:
                raw = disk_text(folder / f)
                if raw is None:
                    continue
                want, who = self._expected.pop(os.path.realpath(folder / f), ("", None))
                if who is None or want != sha(raw):
                    who = who_is("the repository" if kind == "repo" else "outside edit")
                self._ingest(sid, f, raw, who)
                self._stamp(sid, f, folder / f)
            for f in gone:
                self._ingest(sid, f, None, who_is("the repository" if kind == "repo" or mass else "outside edit"))
            self.db.bump()

    def _stamp(self, sid: int, file: str, path: Path) -> None:
        with contextlib.suppress(OSError), self.db.tx() as c:
            st = path.stat()
            c.execute("UPDATE documents SET mtime=?, size=? WHERE scope_id=? AND file=?", (st.st_mtime_ns, st.st_size, sid, file))

    # ── text -> facts ───────────────────────────────────────────────────────
    def _ingest(self, sid: int, file: str, raw: str | None, who: Who, *, moved: bool = False) -> None:
        """Make the facts of one note match its text: same statement, same fact; a reworded one is a new version; one that
        says otherwise replaces the old fact; one that is gone is retired."""
        from axon.features import memory_files as mf
        doc = self.db.one("SELECT * FROM documents WHERE scope_id=? AND file=?", (sid, file))
        old = self.db.all("SELECT * FROM facts WHERE doc_id=? AND status='active' ORDER BY position, id", (doc["id"],)) if doc else []
        with self.db.tx() as c:
            if raw is None:
                for f in old:
                    self._retire(f, who, "moved" if moved else "deleted", bury=who.forgets and not moved)
                if doc:
                    c.execute("DELETE FROM documents WHERE id=?", (doc["id"],))
                return
            note = read_note(raw, file)
            if doc and doc["sha"] == sha(raw):
                return
            c.execute("INSERT INTO documents(scope_id, file, title, type, sha) VALUES(?,?,?,?,?) ON CONFLICT(scope_id, file) DO UPDATE SET title=excluded.title, "
                      "type=excluded.type, sha=excluded.sha", (sid, file, note.title, note.type, sha(raw)))
            doc_id = self.db.one("SELECT id FROM documents WHERE scope_id=? AND file=?", (sid, file))["id"]      # type: ignore[index]
            topic = _TOPIC_FILES.get(file.replace("-older", "")) or TOPIC_OF_TYPE.get(note.type, "facts")
            by_norm: dict[str, list[Any]] = {}
            for f in old:
                by_norm.setdefault(f["norm"], []).append(f)
            fresh: list[tuple[int, str]] = []
            parts = tx.units(note.body)
            for pos, u in enumerate(parts):
                n = tx.norm(u.text) or u.text.strip()
                same = by_norm.get(n)
                if same:
                    f = same.pop(0)
                    if f["position"] != pos or f["text"] != u.text:
                        c.execute("UPDATE facts SET position=?, text=? WHERE id=?", (pos, u.text, f["id"]))
                elif not mf.scan_secrets(u.text):
                    fresh.append((pos, u.text))
            left = [f for fs in by_norm.values() for f in fs]
            for pos, t in fresh:
                cl = tx.claim(t)
                was = next((f for f in left if tx.contradicts(cl, tx.claim(f["text"]))), None)      # the note's text is already rewritten
                if was is not None:
                    left.remove(was)
                    new_id = self._add(sid, doc_id, pos, topic, t, who, note.title)
                    self._supersede(was, new_id, who, tx.contradicts(cl, tx.claim(was["text"])))
                    continue
                was = max(left, key=lambda f: tx.alike(cl.key, tx.key(f["text"])), default=None)
                if was is not None and (tx.same(cl, tx.claim(was["text"])) or tx.alike(cl.key, tx.key(was["text"])) >= 0.5):
                    left.remove(was)
                    self._reword(was, pos, t, who, note.title)
                else:
                    self._add(sid, doc_id, pos, topic, t, who, note.title)
            rewritten = bool(fresh) and not any(u.bullet for u in parts)         # prose replaced by other prose is an edit
            for f in left:
                self._retire(f, who, "removed", bury=who.forgets and not moved and not rewritten)

    def _index(self, fact_id: int, text: str = "", context: str = "") -> None:
        with self.db.tx() as c:
            for table, on in (("facts_fts", self.db.fts), ("facts_tri", self.db.trigram)):
                if on:
                    c.execute(f"DELETE FROM {table} WHERE rowid=?", (fact_id,))
                    if text:
                        c.execute(f"INSERT INTO {table}(rowid, text, context) VALUES(?,?,?)", (fact_id, text, context))

    def _add(self, sid: int, doc_id: int | None, pos: int, topic: str, text: str, who: Who, title: str = "", valid_until: float | None = None) -> int:
        cl, now = tx.claim(text), time.time()
        with self.db.tx() as c:
            if not who.automatic:
                self.unbury([sid], text)
            back = self.db.one("SELECT * FROM facts WHERE scope_id=? AND norm=? AND status='retired' ORDER BY updated DESC LIMIT 1", (sid, cl.norm))
            if back is not None:                                    # restored, undone or moved between notes: the same fact, with its history
                c.execute("UPDATE facts SET status='active', doc_id=?, position=?, topic=?, text=?, updated=?, version=version+1, reason='', "
                          "said_at=MAX(said_at, ?), ended_at=NULL, trust=MAX(trust, ?), confidence=MAX(confidence, ?) WHERE id=?",
                          (doc_id, pos, topic, text, now, who.said_at or 0, who.trust, who.trust, back["id"]))
                fid, version = int(back["id"]), int(back["version"]) + 1
            else:
                fid = int(c.execute("""INSERT INTO facts(scope_id, doc_id, position, kind, topic, slot, polarity, text, norm, status, origin, trust, confidence,
                    importance, valid_until, created, updated, said_at) VALUES(?,?,?,?,?,?,?,?,?,'active',?,?,?,?,?,?,?,?)""",
                                    (sid, doc_id, pos, kind_of(text, topic), topic, cl.slot, cl.polarity, text, cl.norm or text.strip(), who.origin, who.trust,
                                     who.trust, importance_of(text, topic), valid_until, now, now, who.said_at or now)).lastrowid or 0)
                version = 1
            c.execute("INSERT INTO fact_versions VALUES(?,?,?,?,?,?,?)", (fid, version, text, who.actor, who.session, "added" if version == 1 else "back", now))
            c.execute("INSERT INTO sources(fact_id, kind, session, quote, ts) VALUES(?,?,?,?,?)", (fid, who.origin, who.session, who.quote, now))
        self._index(fid, text, title)
        return fid

    def _reword(self, f: Any, pos: int, text: str, who: Who, title: str) -> None:
        cl, now, version = tx.claim(text), time.time(), int(f["version"]) + 1
        with self.db.tx() as c:
            c.execute("UPDATE facts SET position=?, text=?, norm=?, slot=?, polarity=?, updated=?, said_at=?, version=?, origin=?, trust=?, confidence=?, importance=?, kind=? WHERE id=?",
                      (pos, text, cl.norm or text.strip(), cl.slot, cl.polarity, now, who.said_at or now, version, who.origin, who.trust, who.trust,
                       importance_of(text, f["topic"]), kind_of(text, f["topic"]), f["id"]))
            c.execute("INSERT INTO fact_versions VALUES(?,?,?,?,?,?,?)", (f["id"], version, text, who.actor, who.session, "reworded", now))
            c.execute("INSERT INTO sources(fact_id, kind, session, quote, ts) VALUES(?,?,?,?,?)", (f["id"], who.origin, who.session, who.quote, now))
            if not who.automatic:
                self.unbury([f["scope_id"]], text)
        self._index(f["id"], text, title)

    def _supersede(self, f: Any, by: int, who: Who, reason: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE facts SET status='superseded', superseded_by=?, updated=?, ended_at=(SELECT said_at FROM facts WHERE id=?), reason=? WHERE id=?",
                      (by, time.time(), by, reason, f["id"]))
        self._index(f["id"])

    def _retire(self, f: Any, who: Who, reason: str, *, bury: bool) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE facts SET status='retired', doc_id=NULL, updated=?, ended_at=?, reason=? WHERE id=?", (time.time(), time.time(), reason, f["id"]))
            c.execute("DELETE FROM retrieval_log WHERE fact_id=?", (f["id"],))                 # its reasons quote the fact's words
            twin = self.db.one("SELECT 1 FROM facts WHERE scope_id=? AND norm=? AND status='active' LIMIT 1", (f["scope_id"], f["norm"]))
            if bury and twin is None:
                self._forget_traces(f, reason, who)
        self._index(f["id"])

    def _forget_traces(self, f: Any, reason: str, who: Who) -> None:
        """A person deleted this fact. What it replaced must not come back in its place, and the words it was taken from
        go. Its own row stays, inactive, so that a restore from the trash finds the history; ``purge`` removes that too."""
        with self.db.tx() as c:
            for i in self.chain([f["id"]], [f["scope_id"]]):
                rows = self.db.all("SELECT text t FROM facts WHERE id=? AND status<>'active' UNION SELECT quote FROM sources WHERE fact_id=? AND quote<>''", (i, i))
                for r in rows:
                    self.bury(f["scope_id"], r["t"], reason, who.actor)
                c.execute("UPDATE sources SET quote='' WHERE fact_id=?", (i,))
                c.execute("DELETE FROM retrieval_log WHERE fact_id=?", (i,))
                c.execute("DELETE FROM proposals WHERE fact_id=? AND scope_id=?", (i, f["scope_id"]))
            for p in self.db.all("SELECT id, old_text, new_text FROM proposals WHERE scope_id=? AND status='open'", (f["scope_id"],)):
                if f["norm"] and any(f["norm"] in tx.norm(t) for t in (p["old_text"], p["new_text"])):
                    c.execute("DELETE FROM proposals WHERE id=?", (p["id"],))

    def link_superseded(self, ws: Path, kind: str, old_ids: Iterable[int], new_text: str, reason: str) -> None:
        """After the note was rewritten: say what replaced the facts that went (they were retired by the rewrite)."""
        new = self.db.one("SELECT id, said_at FROM facts WHERE scope_id=? AND norm=? AND status='active' ORDER BY id DESC LIMIT 1", (self.note_scope(ws, kind), tx.norm(new_text)))
        if new is None:
            return
        with self.db.tx() as c:
            for i in old_ids:
                if i != new["id"]:
                    c.execute("UPDATE facts SET status='superseded', superseded_by=?, ended_at=?, reason=? WHERE id=? AND status<>'active' AND scope_id=?",
                              (new["id"], new["said_at"], reason, i, self.note_scope(ws, kind)))

    def seen_again(self, fact_id: int, who: Who, scope_ids: Iterable[int]) -> None:
        """Somebody said a known fact once more: that makes it surer, not longer."""
        if self.fact(fact_id, scope_ids) is None:
            return
        with self.db.tx() as c:
            c.execute("UPDATE facts SET said_at=MAX(said_at, ?) WHERE id=?", (who.said_at or time.time(), fact_id))
            c.execute("UPDATE facts SET confidence=MIN(1.0, confidence+0.1), trust=MAX(trust, ?), origin=CASE WHEN ?>trust THEN ? ELSE origin END, updated=? WHERE id=?",
                      (who.trust, who.trust, who.origin, time.time(), fact_id))

    def pin(self, fact_id: int, scope_ids: Iterable[int], on: bool = True) -> bool:
        with self.db.writing(), self.db.tx() as c:
            if self.fact(fact_id, scope_ids) is None:
                return False
            c.execute("UPDATE facts SET pinned=? WHERE id=?", (int(on), fact_id))
            self.db.bump()
        return True

    # ── facts without a file: this chat only, this task only ────────────────
    def note_for(self, kind: str, text: str, who: Who, *, session: str, task: str = "", valid_until: float | None = None) -> int | None:
        """Keep a statement for one chat (``session``) or one task in it. It has no Markdown copy and no other chat sees it."""
        from axon.features import memory_files as mf
        if kind not in ("session", "task") or not session or (kind == "task" and not task):
            raise ValueError("A session note needs a session; a task note also needs a task.")
        if mf.scan_secrets(text):
            return None
        with self.writing():
            sid = self.scope_id(kind, key=f"session:{session}" if kind == "session" else f"task:{session}:{task}")
            new = tx.claim(text)
            with self.db.tx():
                clash = []
                for f in self.facts([sid]):
                    if tx.same(new, tx.claim(f["text"])) == "known":
                        return int(f["id"])
                    if tx.contradicts(new, tx.claim(f["text"])) or tx.same(new, tx.claim(f["text"])):
                        clash.append(f)
                fid = self._add(sid, None, 0, "conventions", text, who, valid_until=valid_until)
                for f in clash:
                    self._supersede(f, fid, who, "said differently later in this chat")
                self.db.bump()
        return fid

    def end(self, session: str, task: str = "") -> int:
        """Forget what was kept for one chat (or one task of it) only."""
        key = f"task:{session}:{task}" if task else f"session:{session}"
        with self.db.writing(), self.db.tx() as c:
            rows = self.db.all("SELECT f.id FROM facts f JOIN scopes s ON s.id=f.scope_id WHERE s.key=? OR (?='' AND s.key LIKE ?)", (key, task, f"task:{session}:%"))
            for r in rows:
                self._index(r["id"])
                c.execute("DELETE FROM facts WHERE id=?", (r["id"],))
            self.db.bump()
        return len(rows)

    # ── proposals ───────────────────────────────────────────────────────────
    def propose(self, ws: Path, op: str, *, new: str = "", old: str = "", file: str = "", topic: str = "", reason: str = "", evidence: str = "",
                trust: float = 0.4, batch: str = "", kind: str = "project") -> int:
        with self.db.writing(), self.db.tx() as c:
            sid = self.note_scope(ws, kind)
            have = self.db.one("SELECT id FROM proposals WHERE scope_id=? AND batch=? AND op=? AND file=? AND old_text=? AND new_text=? AND status='open'",
                               (sid, batch, op, file, old, new))
            if have:
                return int(have["id"])
            was = next((f for f in self.facts([sid]) if f["norm"] == tx.norm(old) and (not file or op == "add" or f["file"] == file)), None) if old else None
            return int(c.execute("INSERT INTO proposals(scope_id, batch, op, file, old_text, new_text, topic, reason, evidence, trust, fact_id, base_version, created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (sid, batch, op, file, old, new, topic, reason, evidence, trust, was["id"] if was else None, was["version"] if was else None, time.time())).lastrowid or 0)

    def proposals(self, ws: Path, *, status: str = "open", batch: str | None = None, kind: str = "project") -> list[Any]:
        sid = self.note_scope(ws, kind)
        q = "SELECT * FROM proposals WHERE scope_id=?" + (" AND status=?" if status else "") + (" AND batch=?" if batch is not None else "") + " ORDER BY id"
        return self.db.all(q, [sid, *([status] if status else []), *([batch] if batch is not None else [])])

    def proposal(self, ws: Path, pid: int) -> Any | None:
        return self.db.one("SELECT * FROM proposals WHERE id=? AND scope_id=?", (pid, self.note_scope(ws, "project")))

    def current(self, p: Any) -> Any | None:
        """The fact a proposal is about, if it still is what it was when the proposal was made; else None: it is stale."""
        f = self.fact(p["fact_id"], [p["scope_id"]]) if p["fact_id"] else None
        return f if f is not None and f["status"] == "active" and f["version"] == p["base_version"] else None

    def settle(self, ws: Path, pid: int, status: str, kind: str = "project") -> None:
        with self.db.tx() as c:
            c.execute("UPDATE proposals SET status=?, decided=? WHERE id=? AND scope_id=?", (status, time.time(), pid, self.note_scope(ws, kind)))

    # ── health ──────────────────────────────────────────────────────────────
    def state(self, ws: Path) -> dict[str, Any]:
        ids = self.visible(ws)
        n = {r["status"]: r["n"] for r in self.db.all(f"SELECT status, COUNT(*) n FROM facts WHERE scope_id IN ({_marks(ids)}) GROUP BY status", list(ids))} if ids else {}
        problems = [f"{r['root']}: {r['problem']}" for r in self.db.all("SELECT root, problem FROM scopes WHERE problem<>''")]
        return {"path": str(self.db.path), "active": n.get("active", 0), "superseded": n.get("superseded", 0), "retired": n.get("retired", 0),
                "deleted_marks": len(self.db.all(f"SELECT 1 FROM tombstones WHERE scope_id IN ({_marks(ids)})", list(ids))) if ids else 0,
                "open_proposals": len(self.proposals(ws)), "full_text": self.db.fts, "problems": problems,
                "backups": sorted({r["backup"] for r in self.db.all("SELECT backup FROM scopes WHERE backup<>''")})}


def _marks(ids: Any) -> str:
    return ",".join("?" * len(ids))


# ─── the store of this Axon home ────────────────────────────────────────────

_OPEN: dict[str, Store] = {}
_OFF: dict[str, tuple[float, str]] = {}
_GUARD = threading.Lock()


def path() -> Path:
    from axon import storage
    return storage.axon_home() / "memory.db"


def get() -> Store | None:
    """The store, or None when it is switched off or cannot be opened; then notes work as plain files."""
    if os.environ.get("AXON_MEMORY_STORE", "").strip().lower() == "files":
        return None
    p = path()
    k = str(p)
    with _GUARD:
        st = _OPEN.get(k)
        if st is not None and st.db.pid == os.getpid() and p.exists():
            return st
        if k in _OFF and time.monotonic() - _OFF[k][0] < 30:
            return None
        if st is not None:
            _OPEN.pop(k)
            if st.db.pid == os.getpid():
                st.db.close()
        try:
            st = _OPEN[k] = Store(p)
            _OFF.pop(k, None)
        except StoreUnavailable as e:
            _OFF[k] = (time.monotonic(), str(e))
            return None
        while len(_OPEN) > 4:                        # tests and long-lived servers visit many homes
            _OPEN.pop(next(iter(_OPEN))).db.close()
        return st


def why_off() -> str:
    """Why :func:`get` gives None ('' when it does not)."""
    if os.environ.get("AXON_MEMORY_STORE", "").strip().lower() == "files":
        return "switched off (AXON_MEMORY_STORE=files)"
    return "" if get() is not None else _OFF.get(str(path()), (0, "unavailable"))[1]


@contextlib.contextmanager
def lock() -> Iterator[Store | None]:
    """Hold the memory write lock for a read-modify-write of any memory file. Without a store there is no lock."""
    st = get()
    if st is None:
        yield None
        return
    with st.writing():
        yield st
