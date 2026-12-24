"""Instructions of skills already used, so a compaction can attach them again.

They are read from the messages about to be removed (the Skill tool's result, or the ``MARK`` Axon puts on the message
a ``/name`` produced, never the text itself), so they are exactly what was shown, and they are kept in the checkpoint. Whether a skill may still be attached is decided when
the summary is written."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from axon.context.messages import Exchange

CHARS_PER_TOKEN = 3.7
EACH_TOKENS = 5_000
TOTAL_TOKENS = 25_000
KEPT = 20                                                   # skills remembered in a checkpoint
MIN_CHARS = 1_000                                           # less room than this is not worth a part of a skill

MARK = "axon_skills"      # on a ``/name`` message: [{"name", "args", "text"}]. Never sent to a provider.

_TOOL = re.compile(r'<skill name="(?P<name>[^"\n]+)"(?P<attrs>[^\n]*)>\n(?P<body>.*)\n</skill>', re.S)
_PATH = re.compile(r' path="([^"]*)"')


def names_in(messages: list[dict[str, Any]], calls: list[Exchange], start: int = 0) -> set[str]:
    """Skills whose instructions are still readable in ``messages[start:]``."""
    found = {str(ex.input.get("skill") or ex.input.get("name") or "").lstrip("/") for ex in calls
             if ex.name == "Skill" and not ex.is_error and ex.index >= start and ex.result and _TOOL.search(ex.result)}
    found.update(str(e["name"]) for m in messages[start:] for e in m.get(MARK) or [])
    return found


def collect(messages: list[dict[str, Any]], calls: list[Exchange], cut: int, held: int | None,
            previous: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The skills of the earlier checkpoint and those used in ``messages[:cut]``, the newest last."""
    found: list[tuple[int, dict[str, Any]]] = []
    for ex in calls:
        if ex.name != "Skill" or ex.is_error or not 0 <= ex.result_index < cut:
            continue
        m = _TOOL.search(ex.result or "")
        if m:
            path = _PATH.search(m.group("attrs"))
            found.append((ex.result_index, {"name": m.group("name"), "text": m.group("body"), "by": "model",
                                            "path": path.group(1) if path else ""}))
    for i in range(cut):
        if i != held:
            for e in messages[i].get(MARK) or []:
                found.append((i, {"name": e["name"], "text": e["text"], "by": "user", "path": ""}))
    skills = {str(s["name"]): {k: v for k, v in s.items() if k != "in_view"} for s in previous or []}
    for _, entry in sorted(found, key=lambda f: f[0]):
        skills.pop(entry["name"], None)                     # used again: the latest rendering, moved to the end
        entry["text"] = entry["text"][:int(EACH_TOKENS * CHARS_PER_TOKEN)]
        skills[entry["name"]] = entry
    shown = names_in(messages, calls, cut)
    if held is not None:
        shown |= {str(e["name"]) for e in messages[held].get(MARK) or []}
    return [{**s, "in_view": True} if s["name"] in shown else s for s in skills.values()][-KEPT:]


def label_typed(message: dict[str, Any], text: str) -> str:
    """A ``/name`` message without the skill's instructions: they are kept apart and attached only while allowed."""
    used = message.get(MARK)
    if not used:
        return text
    args = str(used[0].get("args") or "").strip()
    label = f"(ran {' '.join('/' + e['name'] for e in used)}" + (f" with: {args}" if args else "") + ")"
    for i, e in enumerate(used):
        text = text.replace(str(e["text"]).strip(), "" if i else label, 1)
    return text.strip()


def _allowed(manager: Any, entry: dict[str, Any]) -> bool:
    """Still there, still switched on and its folder still trusted."""
    refresh = getattr(manager, "refresh_if_changed", None)
    if callable(refresh):
        refresh()
    skill = manager.get(entry["name"])
    if skill is None or (entry.get("by") == "model" and getattr(skill, "disable_model_invocation", False)):
        return False
    if entry.get("path") and Path(str(getattr(skill, "path", ""))) != Path(entry["path"]):
        return False                                        # another skill now has this name
    return bool(manager.grants_apply(skill))


def block(skills: list[dict[str, Any]] | None, agent: Any, max_tokens: int) -> str:
    """The section attached to a summary: newest first, each and together within the budget. "" when there is none."""
    manager = getattr(agent, "skills", None)
    if not skills or manager is None:
        return ""
    room = int(min(TOTAL_TOKENS, max_tokens) * CHARS_PER_TOKEN)
    parts: list[str] = []
    left_out: list[str] = []
    for entry in reversed(skills):
        if entry.get("in_view") or not _allowed(manager, entry):
            continue
        text = str(entry.get("text") or "").replace("</skill", "<\\/skill")
        limit = min(room, int(EACH_TOKENS * CHARS_PER_TOKEN))
        if len(text) > limit:
            if limit < MIN_CHARS:
                left_out.append(f"/{entry['name']}")
                continue
            text = text[:limit] + "\n[... the rest of these instructions is left out; load the skill again for it ...]"
        room -= len(text)
        parts.append(f'<skill name="{entry["name"]}">\n{text}\n</skill>')
    if left_out:
        parts.append(f"(Also used, not repeated here: {', '.join(left_out)}. Load one again before relying on it.)")
    return "## Instructions of skills used earlier, newest first (they still apply)\n\n" + "\n\n".join(parts) if parts else ""
