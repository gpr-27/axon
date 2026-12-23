"""The files re-read from disk after a compaction ("their current contents").

The copies sit in the system prompt, which is not rebuilt on every step, so a copy is wrong as soon as its file
changes. :meth:`RecentFiles.refresh` drops the copy of a file that changed, by any tool or program, and leaves one line."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

HEAD = ("## Files you edited recently (re-read from disk after context compaction)\n\n"
        "These are their current contents; prefer them over anything in the summary.")
CHANGED = "- {name}: changed since it was re-read. Go by the later edits in this conversation, or Read it again."
MAX_FILE_BYTES = 2_000_000


@dataclass
class _Copy:
    name: str
    path: Path
    stamp: tuple[int, int] | None
    text: str


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


class RecentFiles:
    def __init__(self) -> None:
        self._copies: list[_Copy] = []
        self._changed: list[str] = []

    def load(self, names: list[str], workspace: Path, *, max_chars: int, total_chars: int,
             on_read: Callable[[Path], Any] | None = None) -> str:
        """Read *names* (newest first), each up to *max_chars* and all of them up to *total_chars*; returns the block."""
        self.clear()
        room = total_chars
        for name in names:
            path = Path(name).expanduser()
            if not path.is_absolute():
                path = workspace / path
            stamp = _stamp(path)
            if room < 500:
                break
            try:
                if stamp is None or not path.is_file() or stamp[1] > MAX_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            limit = min(max_chars, room)
            if len(text) > limit:
                text = text[:limit] + "\n[... truncated; Read the file for the rest ...]"
            room -= len(text)
            if on_read is not None:
                on_read(path)
            self._copies.append(_Copy(name, path, stamp, text))
        return self.text()

    def refresh(self) -> bool:
        """Drop the copies whose file changed since it was read. True when the block changed."""
        stale = [c for c in self._copies if _stamp(c.path) != c.stamp]
        if not stale:
            return False
        self._copies = [c for c in self._copies if c not in stale]
        self._changed += [c.name for c in stale]
        return True

    def text(self) -> str:
        parts = [HEAD] if self._copies else (["## Files you edited recently"] if self._changed else [])
        parts += [f"### {c.name}\n```\n{c.text}\n```" for c in self._copies]
        if self._changed:
            parts.append("\n".join(CHANGED.format(name=n) for n in self._changed))
        return "\n\n".join(parts)

    def clear(self) -> None:
        self._copies, self._changed = [], []
