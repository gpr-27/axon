"""What the model reads of a large tool output: its start and its end. The complete output is saved in the session's
``outputs`` folder (private to you, removed with the session) and the result says where."""
from __future__ import annotations

from typing import Any

# Read pages its own results (whole lines, "continue with offset=N") and skill instructions must arrive whole: cutting
# out their middle would break either.
SELF_PAGING = frozenset({"Read", "Skill"})
SELF_PAGING_CAP = 150_000
LONG_LINE = 2_000          # Read shows no more of a line than this


def size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def limit_for(settings: Any, tool_name: str) -> int:
    """The inline limit in bytes of UTF-8 (``tool_output_cap``; 0: none)."""
    cap = int(getattr(settings, "tool_output_cap", 0) or 0)
    if cap > 0 and tool_name in SELF_PAGING and "tool_output_cap" not in getattr(settings, "model_fields_set", set()):
        return max(cap, SELF_PAGING_CAP)
    return cap


def _fitting(text: str, room: int) -> int:
    """How many characters from the start of *text* fit in *room* bytes. Never part of a character."""
    return len(text[:room].encode("utf-8", "surrogatepass")[:room].decode("utf-8", "ignore"))


def ends(text: str, limit: int) -> tuple[str, str]:
    """The start and the end of *text*, together at most *limit* bytes, cut at line breaks where one is near."""
    half = limit // 2
    head = text[:_fitting(text, half)]
    tail = text[::-1]
    tail = tail[:_fitting(tail, half)][::-1]
    cut = head.rfind("\n")
    if cut >= len(head) * 0.8:
        head = head[:cut]
    cut = tail.find("\n")
    if 0 <= cut <= len(tail) * 0.2:
        tail = tail[cut + 1:]
    return head, tail


def shorten(text: str, limit: int, where: str) -> str:
    head, tail = ends(text, limit)
    note = f"[... {len(text) - len(head) - len(tail):,} characters omitted"
    if where:
        note += f"; the full output is saved at {where}\nRead it in parts with offset and limit"
        if any(len(line) > LONG_LINE for line in text.splitlines()):
            note += "; it has lines longer than Read shows, so use a shell command such as cut or head for those"
    return f"{head}\n\n{note} ...]\n\n{tail}"
