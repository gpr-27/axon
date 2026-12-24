"""
How each turn ended, saved in the session transcript (a ``turn_end`` record), so a redraw or a resume shows the
same footer the person saw live. Readers that do not know the record type skip it.
"""
from __future__ import annotations

from typing import Any


def save(agent: Any, end: dict[str, Any], prompt: str, result: Any) -> None:
    """Never raises: a transcript that cannot be written must not replace the turn's own outcome or error."""
    try:
        typed = prompt if getattr(agent, "_turn_from", "") == "user" else ""
        note = str(getattr(result, "error", None) or getattr(result, "final_text", None) or end.get("error") or "")
        agent.session.append("turn_end", {
            **{k: end.get(k) for k in ("stop_reason", "iterations", "tool_calls", "input_tokens", "output_tokens", "duration_s")},
            "note": note[-4000:], "prompt": str(typed)[:20000], "session_cost": float(agent.get_combined_cost()),
        })
    except Exception:       # the footer is then worked out from the other records
        pass
