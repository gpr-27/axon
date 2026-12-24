"""First use of a memory folder: copy the originals, read them, check that nothing is missing.

The notes on disk are not changed, moved or deleted by this; they stay the copy people edit. Everything is one transaction,
so an interrupted import leaves nothing behind but an unfinished copy (``*.partial``), which the next run replaces. A folder
that was imported once is only synced afterwards."""
from __future__ import annotations

import contextlib
import re
import shutil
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
    for p in sorted(folder.glob("*.md")):
        if p.is_file():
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
    from axon.memory.store import disk_text, read_note
    have: dict[str, set[str]] = {}
    for r in store.db.all("SELECT d.file, f.norm FROM facts f JOIN documents d ON d.id=f.doc_id WHERE f.scope_id=? AND f.status='active'", (sid,)):
        have.setdefault(r["file"], set()).add(r["norm"])
    out = []
    for name in files:
        raw = disk_text(folder / name)
        for u in tx.units(read_note(raw or "", name).body):
            if (tx.norm(u.text) or u.text.strip()) not in have.get(name, set()) and not mf.scan_secrets(u.text):
                out.append(f"{name}: {tx.one_line(u.text)[:80]}")
    return out


def first_use(store: "Store", ws: Path, kind: str, sid: int, folder: Path) -> dict[str, Any]:
    """Called with the write lock held. On any problem the folder keeps working as plain files, and the reason is kept."""
    from axon.features import memory_files as mf
    from axon.memory.store import disk_text
    files = [p.name for p in mf.memory_files(folder)]
    rep: dict[str, Any] = {"scope": kind, "folder": str(folder), "files": len(files), "facts": 0, "backup": "", "problem": ""}
    try:
        dest = _copy(folder, kind, sid) if files else None
        rep["backup"] = str(dest or "")
        with store.db.tx() as c:
            for name in files:
                raw = disk_text(folder / name)
                if raw is not None:
                    store._ingest(sid, name, raw, _who(ws, kind, name))
                    store._stamp(sid, name, folder / name)
            lost = missing(store, sid, folder, files)
            if lost:
                raise ValueError(f"{len(lost)} statement(s) could not be read in, for example {lost[0]}")
            rep["facts"] = c.execute("SELECT COUNT(*) FROM facts WHERE scope_id=?", (sid,)).fetchone()[0]
            c.execute("UPDATE scopes SET imported=?, backup=?, problem='' WHERE id=?", (time.time(), rep["backup"], sid))
            store.db.bump()
    except (OSError, ValueError) as e:
        rep["problem"] = str(e)
        with contextlib.suppress(OSError), store.db.tx() as c:
            c.execute("UPDATE scopes SET problem=? WHERE id=?", (rep["problem"], sid))
    if files or rep["problem"]:
        store.last_import.append(rep)
    return rep
