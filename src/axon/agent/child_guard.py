"""What a subagent may do: never more than its parent at that moment, and an isolated one only writes in its own copy.

The subagent judges its calls through :class:`ChildPermissions`, a view of the parent's permission engine (same rules, same
"always allow" answers). Paths inside the worktree are judged as the same file of the user's folder, so the project's rules
apply to the copy. The shell check reads the command line only: it cannot see a path a program builds while running (the
shell sandbox is the boundary for that).
"""
from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path
from typing import Any

from axon.permissions.engine import Decision
from axon.permissions.paths import is_within
from axon.permissions.rules import PATH_ARG_KEYS, tool_paths

_RANK = {"allow": 0, "ask": 1, "deny": 2}
_ASKING_MODES = ("default", "acceptEdits")


class ChildPermissions:
    def __init__(self, parent: Any, *, copy: Path | None = None, cwd: Path | None = None, extra: tuple[Path, ...] = ()) -> None:
        """*copy* is the worktree of an isolated subagent and *cwd* the folder it works in (None: it shares the folder)."""
        self._parent, self._engine = parent, parent.permissions
        self._copy = Path(os.path.realpath(copy)) if copy else None
        self._literal = str(copy) if copy else ""
        self._cwd = Path(cwd or copy) if copy else None
        self._extra = tuple(extra)

    def __getattr__(self, name: str) -> Any:       # rules, add_session_rule, ... are the parent's
        return getattr(self.__dict__["_engine"], name)

    def check(self, tool: Any, args: dict[str, Any], mode: str | None = None) -> Decision:
        args = args if isinstance(args, dict) else {}
        live = str(getattr(self._parent.settings, "mode", "default"))
        mode = str(mode or live)
        name = getattr(tool, "name", str(tool))
        blocked = self._outside_copy(name, tool, args, (mode, live)) if self._copy else None
        if blocked is not None and blocked.outcome == "deny":
            return blocked
        judged = self._as_parent_sees(name, args) if self._copy else args
        decision = self._engine.check(tool, judged, mode)
        if live != mode:                                   # the parent changed mode since this subagent started
            now = self._engine.check(tool, judged, live)
            if _RANK[now.outcome] > _RANK[decision.outcome]:
                decision = now
            if mode == "auto" and decision.outcome == "ask":
                decision = dataclasses.replace(decision, hard=True)       # no classifier may answer for the stricter parent
        if blocked is not None and _RANK[decision.outcome] <= _RANK["ask"]:
            return blocked
        return decision

    # ── the isolated copy ──
    @property
    def _main(self) -> Path:
        """The user's checkout: the repository that holds the workspace."""
        ws = Path(os.path.realpath(self._engine.settings.workspace))
        return next((p for p in (ws, *ws.parents) if (p / ".git").exists()), ws)

    def _resolve(self, raw: str) -> Path:
        path = Path(raw).expanduser()
        return Path(os.path.realpath(path if path.is_absolute() else self._cwd / path))

    def _as_parent_sees(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """The same call, with places inside the worktree named as the same places of the user's checkout."""
        out = dict(args)
        main = str(self._main)
        if name == "Bash":
            command = str(args.get("command", ""))
            for prefix in (str(self._copy), self._literal):
                command = command.replace(prefix, main)
            out["command"] = command
            return out
        for key in PATH_ARG_KEYS:
            value = out.get(key)
            if isinstance(value, str) and Path(value).expanduser().is_absolute():
                real = self._resolve(value)
                if is_within(self._copy, real):
                    out[key] = str(Path(main) / os.path.relpath(real, self._copy))
        return out

    def _outside_copy(self, name: str, tool: Any, args: dict[str, Any], modes: tuple[str, str]) -> Decision | None:
        if getattr(tool, "readonly", False):
            return None
        main = self._main
        if name == "Bash":
            hit = self._shell_names(str(args.get("command", "")), main)
            if not hit:
                return None
            why = (f"This agent works in its own copy of the project, and the command names the main checkout ({hit}). "
                   f"Use paths inside {self._cwd}.")
            return Decision("ask" if all(m in _ASKING_MODES for m in modes) else "deny", why, hard=True)
        for raw in tool_paths(name, args):
            real = self._resolve(raw)
            if is_within(self._copy, real) or any(is_within(d, real) for d in self._extra):
                continue
            why = f"This agent works in its own copy of the project: {raw} leads outside it. Use a path inside {self._cwd}."
            if is_within(main, real):
                return Decision("deny", why, hard=True)
            if not any(is_within(d, real) for d in self._engine.working_dirs()):
                return Decision("ask", why, hard=True)
        return None

    def _shell_names(self, command: str, main: Path) -> str:
        """The first word of *command* that leads into the main checkout ('' when none does). The program a command
        runs may live there (the project's own virtualenv does); what it is given may not."""
        starts = True
        spellings = {str(main), str(self._engine.settings.workspace)}
        for word in re.findall(r"\"[^\"]*\"|'[^']*'|[;&|()<>\n]+|[^\s;&|()<>\"']+", command):
            if word[0] in ";&|()<>\n":
                starts = word[0] not in "<>"
                continue
            program, starts = starts, False
            text = word.strip("\"'")
            if program:
                starts = bool(re.match(r"^\w+=", text))          # VAR=value in front of the program
                if not starts:
                    continue
            text = text.split("=", 1)[-1] if re.match(r"^(-[\w-]*|\w+)=", text) else text
            if not text or text.startswith("-"):
                continue
            text = os.path.expandvars(text.replace("$PWD", str(self._cwd)))
            outer = text.replace(str(self._copy), "").replace(self._literal, "")     # quoted code, say: open('<main>/x')
            if any(re.search(re.escape(s) + r"(?![\w.-])", outer) for s in spellings):
                return text[:200]
            try:
                real = self._resolve(text)
            except (OSError, ValueError):
                real = None
            if real is not None and is_within(self._copy, real):
                continue
            try:
                path_like = text.startswith(("/", "~")) or ".." in text or (self._cwd / text).exists()
            except (OSError, ValueError):          # a word too long to be a file name
                path_like = False
            if real is not None and path_like and is_within(main, real):
                return text[:200]
        return ""
