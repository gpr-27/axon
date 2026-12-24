"""Instructions of skills already used, so a compaction can attach them again.

They are read from the messages about to be removed (the Skill tool's result, or a ``/name`` the person typed), so they
are exactly what was shown, and they are kept in the checkpoint. Whether a skill may still be attached is decided when
the summary is written."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from axon.context.messages import Exchange, text_of

CHARS_PER_TOKEN = 3.7
EACH_TOKENS = 5_000
TOTAL_TOKENS = 25_000
KEPT = 20                                                   # skills remembered in a checkpoint
MIN_CHARS = 1_000                                           # less room than this is not worth a part of a skill

_TOOL = re.compile(r'<skill name="(?P<name>[^"\n]+)"(?P<attrs>[^\n]*)>\n(?P<body>.*)\n</skill>', re.S)
_PATH = re.compile(r' path="([^"]*)"')
_HEADER = re.compile(r"^## Skill: /(\S+)$", re.M)
_HOOK = "\n\n<user-prompt-submit-hook>"


def _typed_sections(text: str) -> list[tuple[str, str, int]]:
    """(name, instructions, start) of the skills in a message ``/name`` produced; [] for any other message."""
    heads = list(_HEADER.finditer(text))
    if not heads:
        return []
    first = heads[0]
    if first.start() and not text[first.end():].startswith("\nBase directory for this skill: "):
        return []
    end = text.find(_HOOK, first.start())
    end = len(text) if end < 0 else end
    out = []
    for i, m in enumerate(heads):
        stop = heads[i + 1].start() if i + 1 < len(heads) else end
        if m.start() < end:
            out.append((m.group(1), text[m.start():stop].strip(), m.start()))
    return out


def names_in(messages: list[dict[str, Any]], calls: list[Exchange], start: int = 0) -> set[str]:
    """Skills whose instructions are still readable in ``messages[start:]``."""
    found = {str(ex.input.get("skill") or ex.input.get("name") or "").lstrip("/") for ex in calls
             if ex.name == "Skill" and not ex.is_error and ex.index >= start and ex.result and _TOOL.search(ex.result)}
    for m in messages[start:]:
        if m.get("role") == "user":
            found.update(name for name, _, _ in _typed_sections(text_of(m.get("content"))))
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
        if i != held and messages[i].get("role") == "user":
            for name, body, _ in _typed_sections(text_of(messages[i].get("content"))):
                found.append((i, {"name": name, "text": body, "by": "user", "path": ""}))
    skills = {str(s["name"]): {k: v for k, v in s.items() if k != "in_view"} for s in previous or []}
    for _, entry in sorted(found, key=lambda f: f[0]):
        skills.pop(entry["name"], None)                     # used again: the latest rendering, moved to the end
        entry["text"] = entry["text"][:int(EACH_TOKENS * CHARS_PER_TOKEN)]
        skills[entry["name"]] = entry
    shown = names_in(messages, calls, cut)
    if held is not None:
        shown |= {name for name, _, _ in _typed_sections(text_of(messages[held].get("content")))}
    return [{**s, "in_view": True} if s["name"] in shown else s for s in skills.values()][-KEPT:]


def label_typed(text: str) -> str:
    """A ``/name`` message without the skill's instructions: they are kept apart and attached only while allowed."""
    sections = _typed_sections(text)
    if not sections:
        return text
    names = " ".join(f"/{name}" for name, _, _ in sections)
    args = next((body.rsplit("\n\nARGUMENTS: ", 1)[1] for _, body, _ in sections if "\n\nARGUMENTS: " in body), "")
    label = f"(ran {names}" + (f" with: {args.strip()}" if args.strip() else "") + ")"
    return f"{text[:sections[0][2]]}{label}".strip()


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
