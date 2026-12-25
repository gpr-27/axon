"""
File checkpoints for /rewind: snapshot files before tool edits and restore them.

Contents are captured as raw bytes so binary files, CRLF line endings and
non-UTF-8 encodings round-trip exactly. Each committed snapshot is one agent turn.
When a session is bound (``set_session``), snapshots are also persisted under
``storage.checkpoints_dir(workspace, session_id)/<n>/`` (``sessions/<id>/checkpoints/<n>/``) so /rewind survives a resume.

The original of a file is on disk before ``capture_before_edit`` returns, that is before the tool changes the file. Until
the turn ends the snapshot's manifest says ``"open": true``; the end of the turn closes it. A process that dies in the
middle of a turn leaves an open snapshot, which the next process lists and can restore like any other.

Rewinding never destroys data: before files are restored, their current contents are saved to
``<session checkpoints>/rewound/<stamp>-current/`` and the undone snapshots are moved to
``<session checkpoints>/rewound/<stamp>-<n>/`` (same manifest format, loadable with
:meth:`CheckpointManager.load_archived`).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axon.errors import ToolError

MAX_SNAPSHOT_BYTES = 20 * 1024 * 1024    # do not hold files bigger than this in memory: they are copied on disk
MAX_STORED_BYTES = 512 * 1024 * 1024     # do not copy files bigger than this at all
INTERRUPTED_LABEL = "(interrupted turn)"


@dataclass(frozen=True)
class Stored:
    """The original of a large file, kept on disk only."""
    path: Path

    def read(self) -> bytes:
        return self.path.read_bytes()


class FileMap(MutableMapping[Path, "bytes | None"]):
    """path -> original bytes (None: the file did not exist). A large original is read from disk each time it is asked for."""

    def __init__(self, files: Mapping[Path, bytes | None] | None = None) -> None:
        self._raw: dict[Path, bytes | Stored | None] = dict(files.items()) if files is not None else {}

    def __getitem__(self, path: Path) -> bytes | None:
        value = self._raw[path]
        return value.read() if isinstance(value, Stored) else value

    def __setitem__(self, path: Path, value: bytes | Stored | None) -> None:
        self._raw[path] = value

    def __delitem__(self, path: Path) -> None:
        del self._raw[path]

    def __contains__(self, path: object) -> bool:
        return path in self._raw

    def __iter__(self) -> Iterator[Path]:
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def clear(self) -> None:
        self._raw.clear()

    def raw(self, path: Path) -> bytes | Stored | None:
        return self._raw[path]

    def copy(self) -> FileMap:
        out = FileMap()
        out._raw = dict(self._raw)
        return out


@dataclass
class Snapshot:
    turn_id: int
    timestamp: float
    files: MutableMapping[Path, bytes | None]  # original bytes, or None if the file did not exist
    label: str = ""
    skipped: list[Path] = field(default_factory=list)
    after: dict[Path, str | None] = field(default_factory=dict)  # sha1 of each file when the turn ended (None = gone); lets a restore notice later edits made outside Axon
    modes: dict[Path, int] = field(default_factory=dict)         # permission bits, for a file that has to be created again
    interrupted: bool = False                                    # left open by a process that ended in the middle of the turn


def digest_bytes(data: bytes | None) -> str | None:
    return hashlib.sha1(data).hexdigest() if data is not None else None


def digest_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        sha = hashlib.sha1()
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                sha.update(chunk)
        return sha.hexdigest()
    except OSError:
        return None


def _raw(files: Mapping[Path, bytes | None], path: Path) -> bytes | Stored | None:
    return files.raw(path) if isinstance(files, FileMap) else files[path]


def _write_blob(target: Path, value: bytes | Path) -> None:
    """Write ``value``, or a copy of the file it names, and wait until it is on disk. No temp file is needed: a blob
    counts only once the manifest names it, and the manifest is written afterwards."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        if isinstance(value, Path):
            with open(value, "rb") as src:
                shutil.copyfileobj(src, out, 1 << 20)
        else:
            out.write(value)
        out.flush()
        os.fsync(out.fileno())


def _put_back(path: Path, original: bytes | Stored) -> None:
    """In one step: a crash or a full disk in the middle leaves the file as it was."""
    from axon.tools.textio import atomic_write_bytes
    if not isinstance(original, Stored):
        atomic_write_bytes(path, original)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.axon-tmp")
    try:
        shutil.copyfile(original.path, tmp)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _unused(path: Path) -> Path:
    n, out = 2, path
    while out.exists():
        out = path.with_name(f"{path.name}-{n}")
        n += 1
    return out


class CheckpointManager:
    def __init__(self, workspace: Path, session_id: str | None = None) -> None:
        self.workspace = Path(workspace).resolve()
        self.history: list[Snapshot] = []
        self._pending_files: FileMap = FileMap()
        self._pending_skipped: list[Path] = []
        self._pending_modes: dict[Path, int] = {}
        self._turn_counter = 0
        self._open_seq: int | None = None         # the folder of the snapshot being filled, <n>/
        self._open_blobs: dict[Path, str] = {}    # the originals already in it
        self._lock = threading.RLock()            # subagents capture into their parent's snapshot from their own threads
        self.session_id: str | None = None
        self._dir: Path | None = None
        if session_id:
            self.set_session(session_id)

    # ── persistence ──
    def set_session(self, session_id: str | None) -> None:
        """Bind to a session: persist new snapshots and load the ones saved earlier."""
        with self._lock:
            if self._open_seq is not None and session_id != self.session_id:
                self.commit_turn_snapshot()       # these edits belong to the session they were made in
            self.session_id = session_id
            self._dir = None
            self.history = []
            self._turn_counter = 0
            if not session_id:
                return
            try:
                from axon import storage
                from axon.session.relayout import migrate_for
                migrate_for(self.workspace, session_id)
                base = storage.session_dir(self.workspace, session_id, create=False) / "checkpoints"
            except Exception:
                return
            self._dir = base
            if base.is_dir():
                for d in sorted((x for x in base.iterdir() if x.is_dir() and x.name.isdigit()), key=lambda x: int(x.name)):
                    self._turn_counter = max(self._turn_counter, int(d.name))
                    snap = self._load_snapshot(d) if int(d.name) != self._open_seq else None
                    if snap is not None:
                        setattr(snap, "_seq", int(d.name))
                        self.history.append(snap)
            if self._open_seq is None and (self._pending_files or self._pending_skipped):
                self._save_open()                 # captured before the session was known

    def branch_to(self, session_id: str) -> None:
        """Go on in a branch of this chat with the same rewind points; the original keeps its own."""
        with self._lock:
            self.commit_turn_snapshot()
            source, self.session_id = self._dir, None
            self.set_session(session_id)
            if source is None or self._dir is None or source == self._dir or not source.is_dir():
                return

            def link(src: str, dst: str) -> None:
                try:
                    os.link(src, dst)                # saved originals are never written again
                except OSError:
                    shutil.copy2(src, dst)
            try:
                shutil.copytree(source, self._dir, dirs_exist_ok=True, copy_function=link)
            except (OSError, shutil.Error):
                pass                                 # what was copied can be restored
            self.set_session(session_id)

    def _load_snapshot(self, d: Path) -> Snapshot | None:
        try:
            meta = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            interrupted = bool(meta.get("open"))
            if interrupted and self._open_elsewhere(meta):
                return None                       # another running Axon is in the middle of this turn
            files, modes = FileMap(), {}
            for i, entry in enumerate(meta.get("files", [])):
                path, blob = Path(entry["path"]), d / Path(str(entry.get("blob") or f"{i}.bin")).name
                if not entry.get("existed"):
                    files[path] = None
                elif blob.stat().st_size > MAX_SNAPSHOT_BYTES:
                    files[path] = Stored(blob)
                else:
                    files[path] = blob.read_bytes()
                if entry.get("mode") is not None:
                    modes[path] = int(entry["mode"])
            after_list = meta.get("after")
            after: dict[Path, str | None] = {}
            if isinstance(after_list, list) and len(after_list) == len(files):
                after = {p: (str(a) if a else None) for p, a in zip(files, after_list)}
            return Snapshot(turn_id=int(meta.get("turn_id", d.name)), timestamp=float(meta.get("timestamp", 0)),
                            files=files, label=str(meta.get("label", "")) or (INTERRUPTED_LABEL if interrupted else ""),
                            skipped=[Path(p) for p in meta.get("skipped", [])], after=after, modes=modes,
                            interrupted=interrupted)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    @staticmethod
    def _open_elsewhere(meta: dict[str, Any]) -> bool:
        from axon.session.children import same_process_alive
        pid = int(meta.get("pid") or 0)
        return pid != os.getpid() and same_process_alive(pid, str(meta.get("pid_started") or ""))

    def _write_snapshot(self, d: Path, snap: Snapshot, blobs: dict[Path, str], is_open: bool = False) -> None:
        """Bring the folder ``d`` up to date with ``snap``: first the originals it lacks (``blobs`` names the ones it
        has), then the manifest, replaced in one step. Raises OSError."""
        from axon.session.store import atomic_write_text
        entries = []
        for path in snap.files:
            value = _raw(snap.files, path)
            entry: dict[str, Any] = {"path": str(path), "existed": value is not None}
            if value is not None:
                if path not in blobs:
                    name = f"{len(blobs)}.bin"
                    _write_blob(d / name, value.path if isinstance(value, Stored) else value)
                    blobs[path] = name
                entry["blob"] = blobs[path]
            if path in snap.modes:
                entry["mode"] = snap.modes[path]
            entries.append(entry)
        meta: dict[str, Any] = {"turn_id": snap.turn_id, "timestamp": snap.timestamp, "label": snap.label,
                                "files": entries, "skipped": [str(p) for p in snap.skipped]}
        if snap.after:
            meta["after"] = [snap.after.get(p) for p in snap.files]
        if is_open:
            from axon.session.children import this_process
            meta["open"] = True
            meta["pid"], meta["pid_started"] = this_process()
        atomic_write_text(d / "manifest.json", json.dumps(meta, indent=1))

    def _next_folder(self) -> int:
        """Create the next free ``<n>/`` and return n. Raises OSError."""
        assert self._dir is not None
        self._dir.mkdir(parents=True, exist_ok=True)
        n = self._turn_counter + 1
        while True:
            try:
                (self._dir / str(n)).mkdir()
                return n
            except FileExistsError:
                n += 1

    def _save_open(self) -> None:
        """Put the snapshot being filled on disk. When that fails (a full or read-only disk) the originals are still in
        memory, so /rewind works in this process, and the end of the turn tries once more."""
        if self._dir is None:
            return
        try:
            if self._open_seq is None:
                self._open_seq = self._turn_counter = self._next_folder()
            snap = Snapshot(turn_id=self._open_seq, timestamp=time.time(), files=self._pending_files,
                            skipped=self._pending_skipped, modes=self._pending_modes)
            self._write_snapshot(self._dir / str(self._open_seq), snap, self._open_blobs, is_open=True)
        except OSError:
            pass    # see above

    def _drop_open(self) -> None:
        """Remove an open snapshot nothing was changed for."""
        if self._dir is not None and self._open_seq is not None:
            shutil.rmtree(self._dir / str(self._open_seq), ignore_errors=True)
        self._open_seq, self._open_blobs = None, {}

    def _forget(self, snap: Snapshot, stamp: str = "") -> None:
        """Move an undone snapshot to ``rewound/`` (kept, no longer offered by /rewind)."""
        if self._dir is None:
            return
        seq = getattr(snap, "_seq", None)
        if seq is None:
            seq = snap.turn_id
        src = self._dir / str(seq)
        if not src.is_dir():
            return
        dest = self._dir / "rewound" / f"{stamp or time.strftime('%Y%m%d-%H%M%S')}-{seq}"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(_unused(dest)))
        except OSError:
            pass    # it stays where it is and is offered again after a resume; the files are already restored

    def _archive_current(self, snaps: list[Snapshot], stamp: str) -> Path | None:
        """Save the current bytes of every file a rewind is about to overwrite or delete. Raises OSError when it cannot."""
        if self._dir is None or not snaps:
            return None
        current, modes = FileMap(), {}
        for pth in dict.fromkeys(p for sn in snaps for p in sn.files):
            if pth.is_file():
                info = pth.stat()
                current[pth] = Stored(pth) if info.st_size > MAX_SNAPSHOT_BYTES else pth.read_bytes()
                modes[pth] = info.st_mode & 0o7777
            else:
                current[pth] = None
        snap = Snapshot(turn_id=-2, timestamp=time.time(), files=current, label="state before /rewind", modes=modes)
        d = _unused(self._dir / "rewound" / f"{stamp}-current")
        d.mkdir(parents=True)
        try:
            self._write_snapshot(d, snap, {})
        except OSError:
            shutil.rmtree(d, ignore_errors=True)
            raise
        return d

    def load_archived(self) -> list[tuple[str, Snapshot]]:
        """Archived snapshots under ``rewound/`` (name, snapshot), oldest first."""
        if self._dir is None:
            return []
        root = self._dir / "rewound"
        out: list[tuple[str, Snapshot]] = []
        try:
            for d in sorted(x for x in root.iterdir() if x.is_dir()):
                snap = self._load_snapshot(d)
                if snap is not None:
                    out.append((d.name, snap))
        except OSError:
            return []
        return out

    def _undo(self, snaps: list[Snapshot]) -> list[str]:
        """Restore ``snaps`` (newest first) after archiving the current file contents."""
        if not snaps:
            return []
        stamp = time.strftime("%Y%m%d-%H%M%S")
        try:
            archive = self._archive_current(snaps, stamp)
        except OSError as e:
            self.history.extend(reversed(snaps))
            return [f"Failed: a copy of what is there now could not be kept ({e.strerror or e}: {e.filename or self._dir}), "
                    "so no file was changed."]
        reverted: list[str] = []
        for snap in snaps:
            reverted.extend(self._restore(snap))
            self._forget(snap, stamp)
        try:
            from axon.session import activity
            activity.record("rewind_code", {"snapshots": len(snaps), "reverted": reverted[:200],
                                            "archive": str(archive) if archive else ""},
                            workspace=self.workspace, session_id=self.session_id or "")
        except Exception:
            pass
        return reverted

    def clear(self) -> None:
        with self._lock:
            self.commit_turn_snapshot()     # what is on disk stays restorable when that session is opened again
            self.history.clear()

    def capture_before_edit(self, p: Path) -> None:
        """Remember a file's current bytes the first time it is touched in this turn. With a session bound they are on
        disk when this returns, so the caller may change the file."""
        resolved = Path(p).resolve()
        with self._lock:
            if resolved in self._pending_files or resolved in self._pending_skipped:
                return
            if resolved.is_file():
                try:
                    info = resolved.stat()
                    if info.st_size > MAX_SNAPSHOT_BYTES:
                        if not self._store_large(resolved, info.st_size):
                            self._pending_skipped.append(resolved)
                    else:
                        self._pending_files[resolved] = resolved.read_bytes()
                    self._pending_modes[resolved] = info.st_mode & 0o7777
                except OSError:
                    self._pending_skipped.append(resolved)
            elif not resolved.exists():
                self._pending_files[resolved] = None
            else:
                return
            self._save_open()

    def _store_large(self, path: Path, size: int) -> bool:
        """Copy a file that is too big for memory straight into the open snapshot."""
        if size > self.max_copy_bytes or self._dir is None:
            return False
        try:
            if self._open_seq is None:
                self._open_seq = self._turn_counter = self._next_folder()
            d = self._dir / str(self._open_seq)
            if shutil.disk_usage(d).free < 2 * size:
                return False
            name = f"{len(self._open_blobs)}.bin"
            _write_blob(d / name, path)
        except OSError:
            return False
        self._open_blobs[path] = name
        self._pending_files[path] = Stored(d / name)
        return True

    @property
    def max_copy_bytes(self) -> int:
        """The largest file a copy is kept of: more with a session bound, because the copy then stays on disk."""
        return MAX_STORED_BYTES if self._dir is not None else MAX_SNAPSHOT_BYTES

    def discard(self, p: Path) -> None:
        """Forget a captured file that was not changed after all."""
        with self._lock:
            self._pending_files.pop(Path(p).resolve(), None)
            if self._pending_files or self._pending_skipped:
                self._save_open()
            else:
                self._drop_open()

    def commit_turn_snapshot(self, turn_id: int | None = None, label: str = "") -> Snapshot | None:
        """Seal the files captured during a turn into one snapshot."""
        with self._lock:
            if not self._pending_files and not self._pending_skipped:
                self._drop_open()
                return None
            if self._open_seq is None:
                self._save_open()               # not on disk yet: no session at capture time, or the write failed
            if self._open_seq is None:
                self._turn_counter += 1
            seq = self._turn_counter if self._open_seq is None else self._open_seq
            snap = Snapshot(
                turn_id=seq if turn_id is None else turn_id,
                timestamp=time.time(),
                files=self._pending_files,
                label=label[:80],
                skipped=self._pending_skipped,
                modes=self._pending_modes,
            )
            snap.after = {p: digest_file(p) for p in snap.files}
            self.history.append(snap)
            if self._dir is not None and self._open_seq is not None:
                setattr(snap, "_seq", seq)
                try:
                    self._write_snapshot(self._dir / str(seq), snap, self._open_blobs)
                except OSError:
                    pass    # the open manifest is still there, so the snapshot can be restored after a resume
            self._pending_files, self._pending_skipped, self._pending_modes = FileMap(), [], {}
            self._open_seq, self._open_blobs = None, {}
            return snap

    def pending_count(self) -> int:
        return len(self._pending_files)

    def _rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.workspace))
        except ValueError:
            return str(path)

    def list_snapshots(self) -> list[Snapshot]:
        """Committed snapshots (oldest first), including uncommitted edits as a final entry."""
        with self._lock:
            snaps = list(self.history)
            if self._pending_files:
                snaps.append(Snapshot(turn_id=-1, timestamp=time.time(), files=self._pending_files.copy(), label="(current turn)"))
            return snaps

    def _restore(self, snap: Snapshot) -> list[str]:
        reverted: list[str] = []
        for path in snap.files:
            name = self._rel(path)
            try:
                original = _raw(snap.files, path)
                if original is None:
                    if path.exists():
                        path.unlink()
                        reverted.append(f"Deleted newly created {name}")
                else:
                    gone = not path.exists()
                    _put_back(path, original)
                    if gone and path in snap.modes:
                        path.chmod(snap.modes[path])
                    reverted.append(f"Restored {name}")
            except (OSError, ToolError) as e:
                reverted.append(f"Failed restoring {name}: {e}")
        for path in snap.skipped:
            reverted.append(f"Skipped {self._rel(path)} (too large or unreadable to snapshot)")
        return reverted

    def rewind_last(self) -> list[str]:
        """Undo the most recent turn's file changes."""
        return self.rewind(1)

    def rewind(self, steps: int = 1) -> list[str]:
        """Undo the last ``steps`` turns (uncommitted edits count as the newest turn)."""
        with self._lock:
            if self._pending_files or self._pending_skipped:
                self.commit_turn_snapshot(label="(current turn)")
            snaps: list[Snapshot] = []
            for _ in range(max(1, steps)):
                if not self.history:
                    break
                snaps.append(self.history.pop())
            return self._undo(snaps)

    def snapshots_since(self, ts: float) -> list[Snapshot]:
        """Committed snapshots taken at or after ``ts`` (plus pending edits), oldest first."""
        return [s for s in self.list_snapshots() if s.turn_id == -1 or s.timestamp >= ts]

    def rewind_to(self, ts: float) -> list[str]:
        """Undo every snapshot taken at or after ``ts`` (newest first), including uncommitted edits."""
        with self._lock:
            if self._pending_files or self._pending_skipped:
                self.commit_turn_snapshot(label="(current turn)")
            snaps: list[Snapshot] = []
            while self.history and self.history[-1].timestamp >= ts:
                snaps.append(self.history.pop())
            return self._undo(snaps)
