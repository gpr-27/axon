"""Projects whose folder is gone: their data is moved to a trash folder, or to the place the project moved to.

Nothing here deletes, except :func:`empty_trash`. ``~/.axon/trash/<time>_<project-key>/`` is a project's data folder as it
was, so putting it back is one rename."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from axon import storage
from axon.errors import AxonError
from axon.session.layout import _read_json, dir_size, session_count, touch_project, update_index

_STAMPED = re.compile(r"\d{8}-\d{6}(?:-\d+)?_(?P<key>.+)")
_MOUNTS = ("/Volumes", "/mnt", "/media", "/run/media", "/net")


def trash_root() -> Path:
    return storage.axon_home() / "trash"


def _row(d: Path) -> dict[str, Any]:
    meta = _read_json(d / "project.json")
    where = str(meta.get("root") or meta.get("workspace") or "")
    return {"key": d.name, "dir": d, "name": str(meta.get("name") or Path(where).name or d.name), "workspace": where,
            "last_opened": str(meta.get("last_opened") or meta.get("created") or ""), "sessions": session_count(d),
            "size": dir_size(d), "git_remote": str(meta.get("git_remote") or "")}


def _dirs(root: Path) -> list[Path]:
    try:
        return sorted(d for d in root.iterdir() if d.is_dir() and not d.is_symlink())
    except OSError:
        return []


def is_gone(workspace: str) -> bool:
    """The folder is not there any more. Not when it is only out of reach: a disk that is not connected, a folder that may
    not be looked into."""
    if not workspace:
        return False                              # it does not say whose it is
    p = Path(workspace)
    try:
        os.lstat(p)
        return False
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return False
    missing = p
    while not os.path.lexists(missing.parent) and missing.parent != missing:
        missing = missing.parent
    above = str(missing.parent)
    return missing != missing.parent and not any(above == m or above.startswith(m + "/") and m.endswith("media") for m in _MOUNTS)


def _in_use(d: Path) -> bool:
    from axon.session import lease
    return any(lease.holder(s) for s in _dirs(d / "sessions"))


def open_elsewhere(d: Path) -> bool:
    """Another process has a chat of this project open."""
    from axon.session import lease
    return any((h := lease.holder(s)) and not lease.is_mine(h) for s in _dirs(d / "sessions"))


def gone_projects() -> list[dict[str, Any]]:
    """Projects whose folder no longer exists, largest first."""
    found = [d for d in _dirs(storage.axon_home() / "projects")
             if is_gone(str((m := _read_json(d / "project.json")).get("root") or m.get("workspace") or ""))]
    return sorted((_row(d) for d in found if not _in_use(d)), key=lambda r: -r["size"])


def to_trash(row: dict[str, Any]) -> Path | None:
    """Move one project's data to the trash. None: it could not be moved, or a chat of it is open; nothing changed then."""
    src = Path(row["dir"])
    if _in_use(src):
        return None
    storage.make_dirs(trash_root())
    stamp, n = time.strftime("%Y%m%d-%H%M%S"), 1
    dest = trash_root() / f"{stamp}_{src.name}"
    while dest.exists():
        n += 1
        dest = trash_root() / f"{stamp}-{n}_{src.name}"
    try:
        os.rename(src, dest)
    except OSError:
        return None
    return dest


def trashed() -> list[dict[str, Any]]:
    """Newest first."""
    return [{**_row(d), "key": m["key"]} for d in reversed(_dirs(trash_root())) if (m := _STAMPED.fullmatch(d.name))]


def put_back(row: dict[str, Any]) -> Path:
    dest = storage.axon_home() / "projects" / row["key"]
    if dest.exists():
        raise AxonError(f"{row['name']} has new data already, so the old data stays in the trash: {row['dir']}")
    storage.make_dirs(dest.parent)
    os.rename(row["dir"], dest)
    return dest


def empty_trash() -> int:
    """Delete the trashed projects for good, with what the memory index holds of them. Returns how many went."""
    gone = 0
    for row in trashed():
        shutil.rmtree(row["dir"], ignore_errors=True)
        if row["dir"].exists():
            continue
        gone += 1
        if not (storage.axon_home() / "projects" / row["key"]).exists():
            forget_memory(row["key"])
    return gone


def forget_memory(key: str) -> None:
    """The memory index and the page of memories must not keep the words of a project that was deleted."""
    from axon.features import memory_page
    _memory_scopes(key, None)
    memory_page.refresh()


def _memory_scopes(key: str, new_key: str | None) -> None:
    """The memory index names a project's notes by their folder: give them the new folder, or (None) drop them."""
    db_file = storage.axon_home() / "memory.db"
    if not db_file.is_file():
        return
    from axon.memory.db import Db, StoreUnavailable
    from axon.memory.importer import backups
    try:
        db = Db(db_file)
    except StoreUnavailable:
        return                                    # the notes themselves are files; the index is made from them
    try:
        with db.writing(), db.tx() as c:
            rows = [r for r in c.execute("SELECT id, kind, key, root FROM scopes").fetchall() if str(r["key"]).startswith(f"~/projects/{key}/")]
            for r in rows:
                if new_key is not None:
                    c.execute("DELETE FROM scopes WHERE key=? AND id NOT IN (SELECT scope_id FROM facts)", (r["key"].replace(key, new_key, 1),))
                    c.execute("UPDATE OR IGNORE scopes SET key=?, root=? WHERE id=?",
                              (r["key"].replace(key, new_key, 1), str(r["root"]).replace(key, new_key, 1), r["id"]))
                    continue
                for name, on in (("facts_fts", db.fts), ("facts_tri", db.trigram)):
                    if on:
                        c.execute(f"DELETE FROM {name} WHERE rowid IN (SELECT id FROM facts WHERE scope_id=?)", (r["id"],))
                c.execute("DELETE FROM scopes WHERE id=?", (r["id"],))
                for copy in backups(r["kind"], r["id"]):          # the notes as they were before the first import
                    shutil.rmtree(copy, ignore_errors=True)
            if rows:
                c.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
        if rows and new_key is None:
            db.scrub()
    except StoreUnavailable:
        pass
    finally:
        db.close()


def moved_here(workspace: Path) -> list[dict[str, Any]]:
    """Projects that were probably this one before it was moved or renamed: their folder is gone and they have chats, and
    the git address is the same, or without one the folder's name."""
    from axon.session.layout import git_info, project_root
    root, remote = project_root(workspace), git_info(workspace)["remote"]
    return [r for r in gone_projects() if r["sessions"]
            and (r["git_remote"] == remote if remote and r["git_remote"] else Path(r["workspace"]).name == root.name)]


def attach(row: dict[str, Any], workspace: Path) -> Path:
    """Give the data of a project that moved to the folder it is in now. What both have (a note of the same name) is kept:
    the old one goes to ``legacy/``."""
    from axon.session.layout import project_root
    from axon.session.relayout import _move, _unique
    src, new_root = Path(row["dir"]), project_root(workspace)
    if _in_use(src):
        raise AxonError(f"A chat of {row['name']} is open in another Axon. Close it first.")
    if storage.axon_home() / "projects" / storage.project_key(workspace) == src:
        return src
    dest = storage.project_dir(workspace)
    notes = any(p.name != "MEMORY.md" for p in (dest / "memory").glob("*.md"))
    for name in ("project.json", "README.md"):
        (src / name).unlink(missing_ok=True)      # both are written anew for the new place
    if not notes and (dest / "memory").is_dir():   # the old notes take its place; an index you wrote here is kept
        _move(dest / "memory", _unique(dest / "legacy" / "memory-new-folder"), dest)
    for child in sorted(src.iterdir()):
        _move(child, dest / child.name, dest)
    if (src / "memory").exists() or any(src.iterdir()):
        raise AxonError(f"Not everything could be moved. The rest is still in {src}")
    src.rmdir()
    _repoint(dest, row["workspace"], str(new_root))
    _memory_scopes(src.name, dest.name)
    if notes:
        from axon.features import memory_files as mf
        mf.reindex(workspace, "project")
    touch_project(workspace)
    update_index(workspace)
    return dest


def _repoint(project: Path, old: str, new: str) -> None:
    """The rewind points name each file by its full path: without this a rewind would write to the old place."""
    from axon.session.store import atomic_write_text
    for f in project.glob("sessions/*/checkpoints/**/manifest.json"):
        try:
            meta = json.loads(f.read_text(encoding="utf-8"))
            for e in meta["files"]:
                e["path"] = _swap(e["path"], old, new)
            meta["skipped"] = [_swap(p, old, new) for p in meta.get("skipped", [])]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        atomic_write_text(f, json.dumps(meta))


def _swap(path: str, old: str, new: str) -> str:
    return new + path[len(old):] if path == old or path.startswith(old.rstrip("/\\") + os.sep) else path
