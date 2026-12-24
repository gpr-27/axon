"""First use of a memory folder: copy the originals, read them, check that nothing is missing.

The notes on disk are not changed, moved or deleted by this; they stay the copy people edit. A small folder is read in one
transaction, a large one by a background thread (:class:`Import`). Cut off, neither leaves more behind than an unfinished
copy (``*.partial``), which the next run replaces, or a first part that the next run completes. A folder that was imported
once is only synced afterwards."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axon.memory import text as tx

if TYPE_CHECKING:
    from axon.memory.store import Store


def backup_root() -> Path:
    from axon import storage
    return storage.axon_home() / "memory-backup"


def backups(kind: str, sid: int, unfinished: bool = False) -> list[Path]:
    """The copies of exactly this scope: ``<time>-<kind>-<number>``. Scope 1 is not scope 12."""
    name = re.compile(rf"\d{{8}}-\d{{6}}(?:\.\d+)?-{re.escape(kind)}-{int(sid)}" + (r"\.partial" if unfinished else r"(?:\.partial)?"))
    root = backup_root()
    return sorted(p for p in root.iterdir() if name.fullmatch(p.name)) if root.is_dir() else []


def _copy(folder: Path, kind: str, sid: int) -> Path:
    """Every ``*.md`` of the folder, byte for byte, under ``memory-backup/<time>-<scope>/``. Verified after copying."""
    from axon import storage
    root = backup_root()
    storage.make_dirs(root)
    for old in backups(kind, sid, unfinished=True):           # ours, from an import that was cut off
        shutil.rmtree(old, ignore_errors=True)
    now, n = time.strftime("%Y%m%d-%H%M%S"), 0
    dest = root / f"{now}-{kind}-{sid}"
    while dest.exists():                                      # from an import that was cut off after its copy, this same second
        n += 1
        dest = root / f"{now}.{n}-{kind}-{sid}"
    part = dest.with_name(dest.name + ".partial")
    storage.make_dirs(part)
    from axon.features import memory_files as mf
    for p in sorted(folder.glob("*.md")):
        if p.is_file() and not (kind == "repo" and mf.is_link(p)):
            data = p.read_bytes()
            with open(part / p.name, "xb", opener=storage.private_opener) as f:
                f.write(data)
            if (part / p.name).read_bytes() != data:
                raise OSError(f"the copy of {p.name} differs from the original")
    (part / "FROM.txt").write_text(f"Copy of {folder}\nmade before Axon first read these notes into its memory database.\n", encoding="utf-8")
    part.replace(dest)
    return dest


def _who(ws: Path, kind: str, file: str) -> Any:
    """Who last wrote this note, as far as the write history knows."""
    from axon.features import memory_history as mh
    from axon.memory.store import Who, who_is
    vs = mh.versions(ws, mh.note_key(kind, file))
    if vs:
        w = who_is(vs[-1].actor, vs[-1].session)
        return Who(w.origin, w.trust, w.actor, w.session, forgets=False)
    return who_is("the repository") if kind == "repo" else Who("file", 0.7, "found at first use", forgets=False)


def missing(store: "Store", sid: int, folder: Path, files: list[str]) -> list[str]:
    """Statements that are in the files and not in the database. Lines that hold a secret are left out on purpose."""
    from axon.features import memory_files as mf
    from axon.memory.store import read_note, read_steady, sha
    have: dict[str, set[str]] = {}
    for r in store.db.all("SELECT d.file, f.norm FROM facts f JOIN documents d ON d.id=f.doc_id WHERE f.scope_id=? AND f.status='active'", (sid,)):
        have.setdefault(r["file"], set()).add(r["norm"])
    shas = {r["file"]: r["sha"] for r in store.db.all("SELECT file, sha FROM documents WHERE scope_id=?", (sid,))}
    out = []
    for name in files:
        got = read_steady(folder / name)
        if got is None or (name in shas and shas[name] != sha(got[0])):
            continue                                                  # changed or deleted meanwhile: the next look reads that in
        for u in tx.units(read_note(got[0], name).body):
            if (tx.norm(u.text) or u.text.strip()) not in have.get(name, set()) and not mf.scan_secrets(u.text):
                out.append(f"{name}: {tx.one_line(u.text)[:80]}")
    return out


def _checked(store: "Store", sid: int, folder: Path, files: list[str], rep: dict[str, Any]) -> None:
    """Nothing is missing: from now on the database counts for this folder."""
    lost = missing(store, sid, folder, files)
    if lost:
        raise ValueError(f"{len(lost)} statement(s) could not be read in, for example {lost[0]}")
    with store.db.tx() as c:
        rep["facts"] = c.execute("SELECT COUNT(*) FROM facts WHERE scope_id=?", (sid,)).fetchone()[0]
        c.execute("UPDATE scopes SET imported=?, backup=?, problem='' WHERE id=?", (time.time(), rep["backup"], sid))
        store.db.bump()


def _failed(store: "Store", sid: int, rep: dict[str, Any], why: str) -> None:
    rep["problem"] = why
    with contextlib.suppress(OSError), store.db.tx() as c:
        for (i,) in c.execute("SELECT id FROM facts WHERE scope_id=?", (sid,)).fetchall():
            store._index(i)
        c.execute("DELETE FROM facts WHERE scope_id=?", (sid,))
        c.execute("DELETE FROM documents WHERE scope_id=?", (sid,))
        c.execute("UPDATE scopes SET problem=? WHERE id=?", (why, sid))


def _report(kind: str, folder: Path, files: list[str]) -> dict[str, Any]:
    return {"scope": kind, "folder": str(folder), "files": len(files), "facts": 0, "backup": "", "problem": ""}


def first_use(store: "Store", ws: Path, kind: str, sid: int, folder: Path, files: list[str]) -> dict[str, Any]:
    """A folder small enough to read while somebody waits, in one transaction. Called with the write lock held. On any
    problem the folder keeps working as plain files, and the reason is kept."""
    from axon.memory.store import read_steady
    rep = _report(kind, folder, files)
    try:
        rep["backup"] = str(_copy(folder, kind, sid) if files else "")
        with store.db.tx():
            for name in files:
                got = read_steady(folder / name)
                if got is not None:
                    store._ingest(sid, name, got[0], _who(ws, kind, name))
                    store._stamp(sid, name, got[1])
            _checked(store, sid, folder, files, rep)
    except (OSError, ValueError) as e:
        _failed(store, sid, rep, str(e))
    if files or rep["problem"]:
        store.last_import.append(rep)
    return rep


AT_ONCE_BYTES = 60_000                 # a folder up to this size is read in while somebody waits (well under a second)
AT_ONCE_FILES = 40
SLICE = 200                            # statements in one transaction of a background import
CLAIM_S = 900.0


def begin(store: "Store", ws: Path, kind: str, sid: int, folder: Path, listing: dict[str, tuple[int, int]] | None) -> None:
    """Read a folder in for the first time: at once when it is small, else in the background."""
    files = sorted(listing or {})
    if len(files) <= AT_ONCE_FILES and sum(size for _t, size in (listing or {}).values()) <= AT_ONCE_BYTES:
        if first_use(store, ws, kind, sid, folder, files)["problem"]:
            store._failed[sid] = listing
        return
    pid, _, since = store.db.meta(f"importing:{sid}").partition(":")
    if pid and int(pid) != os.getpid() and time.time() - float(since) < CLAIM_S and _alive(int(pid)):
        return                                                       # another Axon process is at it
    store.db.set_meta(f"importing:{sid}", f"{os.getpid()}:{time.time()}")
    job = store._importing[sid] = Import(store, ws, kind, sid, folder, listing or {})
    job.start()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:                                                   # it runs, as somebody else
        return True
    return True


class Import(threading.Thread):
    """Read a large folder in, a few statements at a time, with the write lock free in between. What was read stays when
    this is cut off, and the next start goes on from there. Until all of it is checked, the notes work as plain files."""

    def __init__(self, store: "Store", ws: Path, kind: str, sid: int, folder: Path, listing: dict[str, tuple[int, int]]) -> None:
        super().__init__(name=f"axon-memory-import-{sid}", daemon=True)
        self.store, self.ws, self.kind, self.sid, self.folder, self.listing = store, Path(ws), kind, sid, folder, listing

    def run(self) -> None:
        files = sorted(self.listing)
        rep = _report(self.kind, self.folder, files)
        st = self.store
        try:
            row = st.db.one("SELECT backup FROM scopes WHERE id=?", (self.sid,))
            rep["backup"] = str(row["backup"] if row else "")
            if not rep["backup"] or not Path(rep["backup"]).is_dir():
                rep["backup"] = str(_copy(self.folder, self.kind, self.sid))
                with st.writing(), st.db.tx() as c:
                    c.execute("UPDATE scopes SET backup=? WHERE id=?", (rep["backup"], self.sid))
            for name in files:
                self._read(name)
            with st.writing():
                _checked(st, self.sid, self.folder, files, rep)
        except (OSError, ValueError) as e:
            with contextlib.suppress(OSError), st.writing():
                _failed(st, self.sid, rep, str(e))
            st._failed[self.sid] = self.listing
            st.notices.append(f"the notes in {self.folder.parent.name}/{self.folder.name} work as plain files, they could not be read in: {e}")
        finally:
            with contextlib.suppress(OSError):
                st.db.set_meta(f"importing:{self.sid}", "")
            st.last_import.append(rep)
            st._importing.pop(self.sid, None)

    def _read(self, name: str) -> None:
        from axon.memory.store import read_note, read_steady
        got = read_steady(self.folder / name)
        if got is None:
            return
        raw, stamp = got
        body = read_note(raw, name).body
        at, who = raw.find(body), _who(self.ws, self.kind, name)
        ends = [u.last for u in tx.units(body)][SLICE - 1::SLICE] if at >= 0 else []
        lines = body.splitlines()
        for end in [*ends, None]:                                     # the note grows until it is the whole one
            with self.store.writing(), self.store.db.tx():
                self.store._ingest(self.sid, name, raw if end is None else raw[:at] + "\n".join(lines[:end + 1]), who)
                if end is None:
                    self.store._stamp(self.sid, name, stamp)
            time.sleep(0.005)                                         # whoever waits for the lock gets it now
