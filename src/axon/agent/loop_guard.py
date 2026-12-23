"""
Loop guard: notices that a turn repeats itself.

A call counts as repeated when the same tool ran with the same arguments and gave the same result, and nothing new
happened in between. A new call, or the same call with another result, is progress and starts the count again, so
running the tests after every edit or polling a command whose output changes is never stopped. The model is told at
``WARN_AT`` identical calls; at ``STOP_AT`` the turn ends and says why.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

WARN_AT = 3
STOP_AT = 6
# Asking again is what these are for.
WAITING_TOOLS = frozenset({"BashOutput", "Monitor"})
_WAITS = re.compile(r"(?:^|[;&|(\n]\s*|\bdo\s+)(?:sleep|wait|watch)\b|\s--(?:watch|wait)\b")
_TIMES = re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|secs?|seconds?|m|min|minutes?)\b|\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b")

NOTE = ("[Axon: {n} identical `{tool}` calls in a row gave the same result. Repeating it will not change anything. "
        "Read the result again and try something else, or say what is missing. At {stop} identical calls the turn is stopped.]")


def _key(name: str, args: Any, content: str, is_error: bool) -> str:
    try:
        text = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(args)
    raw = "\x00".join((name, text, str(is_error), _TIMES.sub("#", content)))
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


class LoopGuard:
    """One per turn."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._repeats: dict[str, int] = {}

    def note(self, calls: Iterable[tuple[str, Any, str, bool]]) -> tuple[str, int]:
        """One batch of (tool, arguments, result, is_error). Returns the call repeated most and how often it has been made
        in a row, or ("", 0) when nothing is repeated. The same call twice in one batch counts once."""
        batch: dict[str, str] = {}
        fresh = False
        for name, args, content, is_error in calls:
            if name in WAITING_TOOLS or (name == "Bash" and isinstance(args, dict) and _WAITS.search(str(args.get("command", "")))):
                continue
            key = _key(name, args, content, is_error)
            fresh = fresh or key not in self._seen
            batch[key] = name
        if fresh:
            self._repeats.clear()
            self._seen.update(batch)
            return "", 0
        worst = ("", 0)
        for key, name in batch.items():
            self._repeats[key] = self._repeats.get(key, 1) + 1
            if self._repeats[key] > worst[1]:
                worst = (name, self._repeats[key])
        return worst


__all__ = ["LoopGuard", "NOTE", "STOP_AT", "WAITING_TOOLS", "WARN_AT"]
