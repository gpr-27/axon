"""Names the turn driver and the modules it is split into both use."""
from __future__ import annotations

from typing import Any

# Tools that are not read-only but may still run concurrently with each other.
PARALLEL_SAFE_TOOLS = frozenset({"Task"})
INTERRUPTED_NOTE = "[Response interrupted by user]"
FILE_PATH_KEYS = ("path", "file_path", "notebook_path")
FILE_TOOLS = frozenset({"Read", "Write", "Edit", "MultiEdit", "Patch", "NotebookEdit"})
WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "Patch", "NotebookEdit"})
SHELL_TOOLS = frozenset({"Bash"})   # their file changes are detected by a workspace snapshot
POST_COMPACT_FILES = 5
POST_COMPACT_FILE_CHARS = 8_000


def _as_float(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0
