"""Who used what in one chat: the main conversation, each subagent, and what Axon asks a model beside them (titles, ...).

Read from the chat's own files, so it is the same for a chat that runs, one that was resumed and one with subagents that
still work: ``session.jsonl``, ``subagents/<n>.jsonl``, and for the calls no transcript has, ``~/.axon/usage.jsonl``.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from axon import storage
from axon.providers.base import Usage
from axon.providers.pricing import cost_details

_BESIDE = {"title": "Chat title", "suggest": "Next-message suggestions", "tips": "Tips", "btw": "Side questions",
           "side_question": "Side questions", "hook": "Hooks", "goal": "Goal check", "memory": "Memory", "memory_learn": "Memory",
           "recap": "Recap", "planner": "Planner", "compact": "Summaries (compaction)", "compaction": "Summaries (compaction)"}


@dataclass
class Call:
    model: str
    usage: Usage
    cost: Decimal
    priced: bool


@dataclass
class Part:
    name: str
    kind: str                  # "main" | "subagent" | "beside"
    status: str = ""           # of a subagent: completed, running, error, ...
    calls: list[Call] = field(default_factory=list)
    api_s: float = 0.0         # time spent waiting for the provider
    tools: Counter[str] = field(default_factory=Counter)
    edits: list[tuple[str, dict[str, Any]]] = field(default_factory=list)      # the calls of edit tools that worked

    def add(self, model: str, usage: Usage, seconds: Any, provider: str | None) -> None:
        r = cost_details(model, usage, provider=provider)
        self.calls.append(Call(model, usage, r.cost, r.priced))
        self.api_s += float(seconds or 0)

    def total(self, what: str) -> int:
        return sum(getattr(c.usage, what) for c in self.calls)

    @property
    def cost(self) -> Decimal:
        return sum((c.cost for c in self.calls), Decimal("0"))

    @property
    def priced(self) -> bool:
        return all(c.priced for c in self.calls)

    @property
    def models(self) -> str:
        names = list(dict.fromkeys(c.model for c in self.calls))
        return names[-1] + (f" +{len(names) - 1}" if len(names) > 1 else "") if names else "-"


def _provider_id(name: Any, seen: dict[str, str], model: str) -> str | None:
    from axon.providers.catalog import PROVIDER_PRESETS
    pid = next((p.id for p in PROVIDER_PRESETS if name and p.name == name), None)
    if pid:
        seen[model] = pid
    return pid or seen.get(model)


def _read(part: Part, path: Path, default_model: str, seen: dict[str, str]) -> None:
    from axon.session.store import _usage_from, iter_records
    asked: dict[str, tuple[str, dict[str, Any]]] = {}
    failed: set[str] = set()
    for rec in iter_records(path):
        kind, d = rec.get("type"), rec.get("data")
        if kind == "tool_results" and isinstance(d, list):
            failed |= {str(r.get("tool_use_id")) for r in d if isinstance(r, dict) and r.get("is_error")}
        elif kind == "tool_result_early" and isinstance(d, dict) and d.get("is_error"):
            failed.add(str(d.get("tool_use_id")))
        elif kind in ("assistant_turn", "compaction") and isinstance(d, dict):
            for t in d.get("tool_uses") or []:
                if isinstance(t, dict) and t.get("name"):
                    part.tools[str(t["name"])] += 1
                    asked[str(t.get("id"))] = (str(t["name"]), t.get("input") if isinstance(t.get("input"), dict) else {})
            if isinstance(d.get("usage"), dict):
                model = str(d.get("model") or default_model)
                call = d.get("call") if isinstance(d.get("call"), dict) else {}
                part.add(model, _usage_from(d["usage"]), d.get("duration_s"), _provider_id(call.get("provider"), seen, model))
    part.edits = [v for k, v in asked.items() if k not in failed]


def _about(sub_file: Path, agent: Any) -> tuple[str, str]:
    """(title, status) of the subagent with that transcript: from its details file, else from the running agent."""
    try:
        d = json.loads((sub_file.parent / f"agent-sub-{sub_file.stem}.meta.json").read_text(encoding="utf-8"))
        return " ".join(str(d.get("title") or d.get("name") or "").split()), str(d.get("status") or "")
    except (OSError, ValueError, AttributeError):
        pass
    try:
        t = next(t for t in agent.subagents.all_tasks() if t.id == f"sub-{sub_file.stem}")
        return " ".join(str(t.title or "").split()), str(t.status)
    except Exception:
        return "", ""


def session_parts(agent: Any) -> list[Part]:
    """The parts of the current chat, the main one first; [] when nothing of it is on disk."""
    store = getattr(agent, "session", None)
    sid = getattr(store, "active_session_id", "")
    if not isinstance(sid, str) or not sid:
        return []
    sid = sid.rsplit("_sub_", 1)[0]
    model, seen = str(agent.settings.model), {}
    main = Part("Main chat", "main")
    file = store._file(sid)
    if file.exists():
        _read(main, file, model, seen)
    parts = [main]
    for f in store._subagent_files(sid):
        title, status = _about(f, agent)
        sub = Part(f"{f.stem.rsplit('_sub_', 1)[-1]} {title or 'Subagent'}", "subagent", status)
        _read(sub, f, model, seen)
        parts.append(sub)
    beside: dict[str, Part] = {}
    for r in _logged(sid):
        source = str(r.get("source") or "")
        if source in ("main", "compact"):            # in the transcript already
            continue
        name = _BESIDE.get(source, source.replace("_", " ").capitalize() or "Other")
        u = {k: int(v or 0) for k, v in (r.get("usage") or {}).items() if k in ("input", "output", "cache_read", "cache_write", "reasoning")}
        beside.setdefault(name, Part(name, "beside")).add(str(r.get("model") or model), Usage(**u), r.get("duration_s"),
                                                          seen.get(str(r.get("model"))))
    parts += beside.values()
    return parts if any(p.calls for p in parts) else []


def _logged(sid: str) -> list[dict[str, Any]]:
    out = []
    try:
        with open(storage.user_file("usage.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                if f'"{sid}"' in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("session") == sid:
                        out.append(r)
    except OSError:
        pass
    return out
