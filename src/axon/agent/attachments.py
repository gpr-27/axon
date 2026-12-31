"""Files the user drops into the prompt are copied under ``~/.axon`` the moment they arrive.

A drop usually names a temporary file, so the copy happens at drop time, not at submit time. The prompt
shows a ``[File #N: name]`` chip; on submit the chip becomes a line telling the model where the saved copy
is. Each session's ``attachments/index.json`` says what was given, from where, and with which message it was sent.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import re
import shlex
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from axon import storage
from axon.permissions.paths import is_protected_path

MAX_STORED_BYTES = 2 * 1024 ** 3        # bigger files are referenced where they are, and the user is told
MAX_DROP_CHARS = 16_384                 # a drop is a few paths; anything longer is ordinary pasted text
INDEX = "index.json"
FILE_CHIP_RE = re.compile(r"\[File #(\d+): ([^\]]*)\]")
_UNSAFE_NAME = re.compile(r"[^\w.\- ]+", re.UNICODE)

_registry: dict[int, "FileAttachment"] = {}
_counter = 1
_LOCK = threading.RLock()
_here = threading.local()
_pending: dict[str, tuple[Path, str, str]] = {}
_SINCE = time.time() - 1


class ProtectedFile(Exception):
    """The dropped file is a credential or system file, so it is not copied or sent."""


@dataclass(frozen=True)
class FileAttachment:
    index: int
    name: str
    stored_path: Path
    original_path: str
    size_bytes: int
    mime_type: str
    by_reference: bool = False          # too large to copy: stored_path is the original

    @property
    def chip(self) -> str:
        return f"[File #{self.index}: {self.name}]"


def reset_for_tests() -> None:
    global _counter
    _registry.clear()
    _pending.clear()
    _counter = 1


def get(index: int) -> FileAttachment | None:
    return _registry.get(index)


def _as_path(token: str) -> Path:
    if token.startswith("file://"):
        from axon.agent.images import unescape_path
        token = unescape_path(token)
    return Path(token).expanduser()


_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _split_drop(text: str) -> list[str]:
    """Split a drop into path tokens. On Windows a backslash is a separator, not an escape, so the POSIX
    splitter would turn C:\\Users\\a into C:Usersa; quotes are kept apart from the separators there."""
    if os.name != "nt":
        return shlex.split(text, posix=True)
    out = []
    for tok in shlex.split(text, posix=False):
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            tok = tok[1:-1]
        out.append(tok)
    return out


def _looks_like_path_line(line: str) -> bool:
    line = line.strip()
    return line.startswith(("/", "~", "'", '"', "file://", "\\\\")) or bool(_WIN_DRIVE_RE.match(line))


def parse_dropped_paths(text: str) -> list[Path]:
    """The paths in *text* when all of it is existing paths, which is how a terminal delivers a drop; else []."""
    text = text.strip()
    if not text or len(text) > MAX_DROP_CHARS:
        return []
    if "\n" in text and not all(_looks_like_path_line(line) for line in text.splitlines()):
        return []
    try:
        tokens = _split_drop(text)
    except ValueError:
        return []
    if not tokens:
        return []
    paths = []
    for token in tokens:
        try:
            path = _as_path(token)
            if not path.is_absolute() or not path.exists():
                return []
        except (OSError, RuntimeError, ValueError):
            return []
        paths.append(path)
    return paths


def _safe_name(name: str) -> str:
    return (_UNSAFE_NAME.sub("_", name).strip(" .") or "file")[:80]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── the index of a chat: attachments/index.json ──
# One entry per thing the person gave: number, kind (image, file, text, page, mention), name, file (inside the chat's
# folder, "" when Axon keeps no copy), came_from, added, size, bytes, pixels, sent_with, message, sha256, chip.

@contextlib.contextmanager
def coming_from(origin: str):
    """What this thread keeps inside the block arrived from *origin* ("web app", "phone")."""
    before = getattr(_here, "origin", "")
    _here.origin = origin
    try:
        yield
    finally:
        _here.origin = before


def _origin() -> str:
    return getattr(_here, "origin", "")


def chat_folder() -> Path:
    return storage.active_session_subdir("attachments").parent


def _slug(text: str, limit: int = 60) -> str:
    return re.sub(r"[\W_]+", "-", text.lower()).strip("-")[:limit].strip("-")


def _human(n: int) -> str:
    return f"{n} B" if n < 1024 else f"{n / 1024:.0f} KB" if n < 1024 ** 2 else f"{n / 1024 ** 2:.1f} MB"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).astimezone().isoformat(timespec="seconds")     # by way of UTC: Windows refuses 0 otherwise


def load_index(folder: Path) -> list[dict[str, Any]]:
    """The entries of the chat in *folder*. An index.jsonl of an older version is turned into index.json."""
    path = folder / "attachments" / INDEX
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return [r for r in rows if isinstance(r, dict)]
    except FileNotFoundError:
        return _convert(folder)
    except (ValueError, TypeError):
        with contextlib.suppress(OSError):          # edited by hand and broken: keep it, do not write over it
            os.replace(path, path.with_name("index.broken.json"))
    except OSError:
        pass
    return []


def save_index(folder: Path, rows: list[dict[str, Any]]) -> bool:
    from axon.session.store import atomic_write_text
    try:
        atomic_write_text(folder / "attachments" / INDEX, json.dumps(rows, indent=2, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def _convert(folder: Path) -> list[dict[str, Any]]:
    old = folder / "attachments" / "index.jsonl"
    try:
        lines = old.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            e = json.loads(line)
            stored = Path(str(e.get("stored") or ""))
            kind = "image" if e.get("kind") == "image" else "file"
            chip = f"[Image #{e.get('index')}]" if kind == "image" else f"[File #{e.get('index')}: {e.get('name')}]"
            rows.append({"number": len(rows) + 1, "kind": kind, "name": str(e.get("name") or ""),
                         "file": stored.relative_to(folder).as_posix() if folder in stored.parents else "",
                         "came_from": str(e.get("original") or ""), "added": _iso(float(e.get("ts") or 0)),
                         "size": _human(int(e.get("size") or 0)), "bytes": int(e.get("size") or 0),
                         "sha256": str(e.get("sha256") or ""), "chip": chip})       # no sent_with: nobody noted it
        except (ValueError, TypeError, AttributeError):
            continue
    if save_index(folder, rows):
        with contextlib.suppress(OSError):
            old.unlink()
    return rows


def _write_private(target: Path, data: bytes | None, source: Path | None) -> None:
    storage.make_dirs(target.parent)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)          # a leftover from an interrupted copy may have looser permissions
    # Owner-only from the first byte: the file may hold a secret and must never be briefly readable by others.
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        if data is not None:
            out.write(data)
        else:
            with open(source, "rb") as src:
                shutil.copyfileobj(src, out, 1024 * 1024)
    os.chmod(partial, 0o600)
    os.replace(partial, target)


def keep(kind: str, sub: str, name: str, *, came_from: str, size: int, sha256: str = "", disk: str = "",
         data: bytes | None = None, source: Path | None = None, chip: str = "") -> Path | None:
    """Note one thing the person gave in the active chat's index and, when *sub* names a folder, keep a copy there
    as ``<sub>/<number>-<disk>`` (owner-only). Returns where the copy is. Raises OSError."""
    from axon.session.activity import redact_text
    folder = chat_folder()
    with _LOCK:
        rows = load_index(folder)
        mine = next((r for r in reversed(rows) if r.get("kind") == kind and sha256 and r.get("sha256") == sha256
                     and r.get("file") and (folder / r["file"]).is_file()), None)
        if mine is None and kind == "mention":
            mine = next((r for r in reversed(rows) if r.get("kind") == kind and r.get("came_from") == came_from), None)
        if mine is not None:
            path = folder / mine["file"] if mine.get("file") else None
            # Not sent yet, or Axon's own copy named again: it is the same thing, not a second one.
            if mine.get("sent_with", 0) is None or (path is not None and source is not None and source.resolve() == path.resolve()):
                if chip and mine.get("sent_with", 0) is None:
                    mine["chip"] = chip
                    save_index(folder, rows)
                return path
        number = max((int(r.get("number") or 0) for r in rows), default=0) + 1
        file, path = "", None
        if mine is not None and mine.get("file"):
            file, path = mine["file"], folder / mine["file"]       # sent again: a new entry, one copy
        elif sub:
            file = f"{sub}/{number:03d}-{disk}"
            path = folder / file
            _write_private(path, data, source)
        row = {"number": number, "kind": kind, "name": redact_text(name), "file": file, "came_from": redact_text(came_from),
               "added": _iso(time.time()), "size": _human(size), "bytes": size}
        if kind in ("image", "page") and path is not None:
            from axon.agent.images import _get_image_dimensions
            w, h = _get_image_dimensions(path)
            if w and h:
                row["pixels"] = f"{w} × {h}"
        row.update(sent_with=None, message="", sha256=sha256, chip=chip)
        save_index(folder, rows + [row])
        return path


def keep_image(source: Path, data: bytes, ext: str, chip: str) -> Path:
    """The copy of a picture (*data*, maybe converted from *source*) in the active chat's images/ folder."""
    folder, source = chat_folder(), source.resolve()
    kind, name, came_from = "image", source.name, _origin()
    if not came_from:
        if source.parent == (folder / "images").resolve() and re.fullmatch(r"clip_\d+", source.stem):
            name, came_from = f"pasted-image{ext}", "clipboard"
        elif storage.state_path("browser_chats").resolve() in source.parents:
            kind, name, came_from = "page", f"pasted-image{ext}", "browser"
        else:
            came_from = str(source)
    path = keep(kind, "images", name, came_from=came_from, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                disk=(_slug(Path(name).stem) or "image") + ext, data=data, source=source, chip=chip)
    if came_from == "clipboard" and path != source:
        source.unlink(missing_ok=True)       # the clipboard's temporary file
    return path


def keep_text(text: str, chip: str = "") -> Path:
    """A large paste, kept in the active chat's pastes/ folder under its first words."""
    from axon.session.activity import redact_text
    from axon.session.guide import encrypted
    data = text.encode("utf-8", "replace")
    sha = hashlib.sha256(data).hexdigest()
    words = "" if encrypted() else " ".join(redact_text(text[:300]).split()[:6])[:60]
    path = keep("text", "pastes", words or "pasted text", came_from=_origin() or "clipboard", size=len(data), sha256=sha,
                disk=(_slug(words, 40) or "pasted-text") + ".txt", data=data, chip=chip)
    plain = chat_folder() / "pastes" / f"{sha[:16]}.txt"        # the terminal's own copy of the same paste
    with contextlib.suppress(OSError):
        if plain.stat().st_mtime >= _SINCE and plain != path:      # older ones are named in transcripts: left alone
            plain.unlink()
    return path


def offer(mark: str, path: Path, name: str, came_from: str) -> None:
    """A file given before its chat is known (the browser panel): the first message holding *mark* takes it in."""
    _pending[mark] = (Path(path), name, came_from)


def _named(row: dict[str, Any], texts: str, folder: Path) -> bool:
    """Does this message carry the upload of *row*?"""
    chip = str(row.get("chip") or "")
    if chip.startswith("[File #"):
        chip = chip.split(":")[0] + ":"
    if chip and (chip in texts or (row.get("kind") == "mention" and f"[File: {chip[1:]}]" in texts)):
        return True
    if row.get("file"):
        path = folder / row["file"]
        if str(path) in texts:
            return True
        if row.get("kind") == "text":
            with contextlib.suppress(OSError):
                content = path.read_text(encoding="utf-8", errors="replace").strip()
                return bool(content) and content in texts
    came = str(row.get("came_from") or "")
    return os.path.isabs(came) and came in texts


def mark_sent(texts: str, number: int, message: str) -> None:
    """Message *number* of the active chat went out: the uploads it carries are noted as sent with it."""
    folder = chat_folder()
    with _LOCK:
        for mark, (path, name, came_from) in list(_pending.items()):
            if mark in texts and path.is_file():
                keep("file", "attachments", name, came_from=came_from, size=path.stat().st_size, sha256=_sha256(path),
                     disk=_safe_name(name), source=path, chip=mark)
                del _pending[mark]
        with contextlib.suppress(OSError):
            for p in sorted((folder / "pastes").glob("*.txt")):       # pastes the terminal saved as they arrived
                if re.fullmatch(r"[0-9a-f]{16}\.txt", p.name) and p.stat().st_mtime >= _SINCE:
                    if keep_text(p.read_text(encoding="utf-8", errors="replace")) != p:
                        p.unlink(missing_ok=True)
        rows, taken, changed = load_index(folder), set(), False
        for row in reversed(rows):
            chip = row.get("chip")
            if row.get("sent_with", 0) is None and chip not in taken and _named(row, texts, folder):
                row["sent_with"], row["message"], changed = number, message, True
                if chip:
                    taken.add(chip)                  # chip numbers start over in a new process: the newest one is meant
        if changed:
            save_index(folder, rows)


def list_session_attachments() -> list[dict[str, Any]]:
    """Everything kept for the active session, oldest first; ``stored`` is where the content is now."""
    folder = chat_folder()
    return [{**r, "stored": str(folder / r["file"]) if r.get("file") else str(r.get("came_from") or "")}
            for r in load_index(folder)]


def ingest_file(path: Path) -> FileAttachment:
    """Copy *path* into the active session's ``attachments/`` folder. Raises ProtectedFile or OSError."""
    global _counter
    path = Path(path)
    if is_protected_path(path):
        raise ProtectedFile(path.name)
    size = path.stat().st_size
    name = path.name
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    index = _counter
    _counter += 1
    chip = f"[File #{index}: {name}]"
    came_from = _origin() or str(path)
    if size > MAX_STORED_BYTES:
        att = FileAttachment(index, name, path, str(path), size, mime, by_reference=True)
        keep("file", "", name, came_from=str(path), size=size, chip=chip)
    else:
        target = keep("file", "attachments", name, came_from=came_from, size=size, sha256=_sha256(path),
                      disk=_safe_name(name), source=path, chip=chip)
        att = FileAttachment(index, name, target, str(path), size, mime)
    _registry[index] = att
    return att


def _lookup(index: int) -> tuple[str, str, int] | None:
    att = _registry.get(index)
    if att is not None:
        return att.name, str(att.stored_path), att.size_bytes
    for row in reversed(list_session_attachments()):
        if row.get("kind") == "file" and str(row.get("chip") or "").startswith(f"[File #{index}:"):
            return str(row.get("name", "")), row["stored"], int(row.get("bytes") or 0)
    return None


def expand_file_chips(text: str) -> str:
    """Replace each ``[File #N: name]`` chip with where the file is saved, for the model."""
    def expand(match: re.Match[str]) -> str:
        found = _lookup(int(match.group(1)))
        if found is None:
            return match.group(0)
        name, stored, size = found
        return f"[File #{match.group(1)}: {name}, {size / 1024:.1f} KB, saved at {stored}]"
    return FILE_CHIP_RE.sub(expand, text)


def looks_like_typed_drop(text: str, workspace: Path | str) -> bool:
    """True when *text* is nothing but existing file paths outside *workspace* and carries no Enter or
    escape sequence: how a terminal without bracketed paste delivers a dropped file (one burst of keys).
    A path inside a sentence, a folder, a path in the workspace or a missing file is not a drop."""
    if not text or "\x1b" in text or "\r" in text or "\n" in text or len(text.strip()) < 3:
        return False
    paths = parse_dropped_paths(text)
    if not paths or any(not p.is_file() for p in paths):
        return False
    try:
        root = Path(workspace).resolve()
        return not any(p.resolve().is_relative_to(root) for p in paths)
    except (OSError, ValueError):
        return False


def secret_labels(data: bytes | str | Path) -> list[str]:
    """What kind of secret a text file's body looks like it holds (the patterns Axon uses for memory files and
    redaction); empty for binary files, big files and clean ones. Reads at most 256 KB; changes nothing."""
    try:
        raw = Path(data).read_bytes()[:256 * 1024] if isinstance(data, Path) else (data.encode("utf-8", "replace") if isinstance(data, str) else data[:256 * 1024])
        if b"\x00" in raw[:4096]:
            return []
        from axon.features.memory_files import scan_secrets
        return scan_secrets(raw.decode("utf-8", errors="replace"))
    except Exception:
        return []


def ingest_drop(text: str) -> tuple[str, str] | None:
    """(text for the prompt, notice) when *text* is a file drop; None when it is ordinary pasted text."""
    from axon.agent.images import IMAGE_EXTENSIONS, ingest_image_file
    paths = parse_dropped_paths(text)
    if not paths or any(p.is_dir() for p in paths):
        return None
    chips, notes = [], []
    for path in paths:
        try:
            if path.suffix.lower() in IMAGE_EXTENSIONS and not is_protected_path(path):
                image = ingest_image_file(str(path))
                if image is None:
                    raise OSError("not readable")
                chips.append(image.label)
                continue
            att = ingest_file(path)
            chips.append(att.chip)
            labels = secret_labels(path)
            if labels:
                notes.append(f"{att.name} looks like it holds a secret ({', '.join(labels[:3])}). It is sent to the model if "
                             f"the model reads it. Delete {att.chip} from the line to leave it out.")
            if att.by_reference:
                notes.append(f"{att.name} is too large to keep a copy; Axon will read it where it is.")
        except ProtectedFile:
            notes.append(f"{path.name} is a protected file, so it was not attached.")
        except OSError as e:
            notes.append(f"Could not save {path.name}: {e.strerror or e}")
    return " ".join(chips), " ".join(notes)
