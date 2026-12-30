"""What a subagent may do: never more than its parent at that moment, and an isolated one only writes in its own copy.

The subagent judges its calls through :class:`ChildPermissions`, a view of the parent's permission engine (same rules, same
"always allow" answers). Paths inside the worktree are judged as the same file of the user's folder, so the project's rules
apply to the copy. The shell check reads the command line only: it cannot see a path a program builds while running (the
shell sandbox is the boundary for that).
"""
from __future__ import annotations

import dataclasses
import glob
import os
import re
import shlex
import sys
import unicodedata
from pathlib import Path
from typing import Any

from axon.agent.worktree import _common_dir
from axon.permissions.engine import Decision
from axon.permissions.paths import is_within
from axon.permissions.rules import PATH_ARG_KEYS, git_call, tool_paths

_RANK = {"allow": 0, "ask": 1, "deny": 2}
_ASKING_MODES = ("default", "acceptEdits")
# Words that run the program named after them, and what may stand between them and it.
_WRAPPERS = {"timeout", "gtimeout", "env", "time", "source", ".", "nohup", "nice", "exec", "command", "if", "then", "else",
             "elif", "do", "while", "until", "!", "{"}
_WRAPPER_ARG = re.compile(r"^(-.*|\d+(\.\d+)?[smhd]?)$")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", text).casefold())


def _inside(base: Path, path: Path) -> bool:
    """is_within, also for another letter case or accent form (macOS and Windows open the same file)."""
    a, b = _fold(str(base)), _fold(str(path))
    return b == a or b.startswith(a.rstrip(os.sep) + os.sep)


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
        if isinstance(args.get("command"), str):          # Bash, PowerShell, Monitor
            command = str(args.get("command", ""))
            command = self._engine.with_scratch(command, command)
            hit = self._shell_names(command, main)
            if not hit and os.name == "nt":      # PowerShell and cmd paths use backslashes, which POSIX splitting eats
                hit = self._shell_names(command.replace("\\", "/"), main)
            if not hit:
                return None
            why = (f"This agent works in its own copy of the project, and the command names the main checkout ({hit}). "
                   f"Use paths inside {self._cwd}.")
            return Decision("ask" if all(m in _ASKING_MODES for m in modes) else "deny", why, hard=True)
        if name == "Git":
            sub, extra_args, _folder = git_call(args)
            if self._writes_shared([sub, *extra_args]):
                return Decision("deny", f"git {sub} would change what this agent's copy shares with your checkout.", hard=True)
        named = tool_paths(name, args, keep_prefixed=True)
        if name in ("Patch", "ApplyPatch", "apply_patch"):     # the headers as written: an absolute one stays absolute
            named += re.findall(r"^(?:\+\+\+|---) (/[^\t\n]+)", str(args.get("patch") or args.get("diff") or ""), re.M)
        for raw in named:
            if raw == "/dev/null":
                continue
            real = self._resolve(raw)
            if is_within(self._copy, real) or any(is_within(d, real) for d in self._extra) or self._engine.in_scratch(str(real)):
                continue
            why = f"This agent works in its own copy of the project: {raw} leads outside it. Use a path inside {self._cwd}."
            if _inside(main, real):
                return Decision("deny", why, hard=True)
            if not any(is_within(d, real) for d in self._engine.working_dirs()):
                return Decision("ask", why, hard=True)
        return None

    def _shell_names(self, command: str, main: Path) -> str:
        """The first word of *command* that leads into the main checkout, or that this check cannot follow ('' when
        neither). The program a command runs may live there (the project's own virtualenv does); what it is given may not."""
        lex = shlex.shlex(command.replace("\\\n", ""), posix=True, punctuation_chars="();<>|&\n")
        lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
        try:
            words = list(lex)
        except ValueError:                       # unbalanced quotes
            return command[:200]
        spellings = [_fold(s) for p in (main, Path(self._engine.settings.workspace)) for s in {str(p), p.as_posix()}]
        starts, wrapped, program_name = True, False, ""
        git_args: list[str] = []
        for word in [*words, "\n"]:
            if not word.strip("();<>|&\n"):
                if program_name == "git" and self._writes_shared(git_args):
                    return "git " + " ".join(git_args)[:200]
                git_args = []
                starts, wrapped, program_name = word[0] not in "<>", False, ""
                continue
            program = starts
            if program:
                base = os.path.basename(word)
                starts = bool(re.match(r"^\w+=", word)) or base in _WRAPPERS or (wrapped and bool(_WRAPPER_ARG.match(word)))
                wrapped = wrapped or base in _WRAPPERS
                if not starts:
                    program_name = base
                    continue
            if program_name == "git":
                git_args.append(word)
            text = re.sub(r"^(-[\w-]*|\w+)=", "", word)
            if text.startswith("-"):
                attached = re.search(r"[/~].*|\.\..*", text)        # -t/path
                text = attached.group(0) if attached else ""
            if not text:
                continue
            text = os.path.expandvars(text.replace("${PWD}", str(self._cwd)).replace("$PWD", str(self._cwd)))
            if ("$" in text or "`" in text) and "/" in text:          # a path only the shell can work out
                return text[:200]
            outer = _fold(text.replace(str(self._copy), "").replace(self._literal, ""))     # quoted code: open('<main>/x')
            if any(re.search(re.escape(s) + r"(?![\w.-])", outer) for s in spellings):
                return text[:200]
            try:
                found = [text]
                if any(c in text for c in "*?["):
                    found += glob.glob(os.path.expanduser(text), root_dir=self._cwd) if sys.version_info >= (3, 10) else []
                for path in found:
                    real = self._resolve(path)
                    path_like = path.startswith(("/", "~")) or os.path.isabs(path) or ".." in path or (self._cwd / path).exists()
                    if path_like and _inside(main, real) and not _inside(self._copy, real):
                        return text[:200]
            except (OSError, ValueError):          # a word too long to be a file name
                continue
        return ""

    def _writes_shared(self, args: list[str]) -> bool:
        """True when this git command writes what every worktree shares, so it could move or drop the user's work."""
        while args and args[0].startswith("-"):
            args = args[2 if args[0] in ("-C", "-c", "--git-dir", "--work-tree") else 1:]
        if not args:
            return False
        sub, rest = args[0].lower(), args[1:]
        if sub in ("update-ref", "symbolic-ref", "switch", "push", "gc", "prune", "filter-branch", "replace"):
            return True
        if sub == "checkout":
            return any(self._is_branch(a) for a in rest[:rest.index("--") if "--" in rest else len(rest)])
        if sub in ("branch", "tag"):
            return any(not a.startswith("-") or a in ("-d", "-D", "-m", "-M", "-c", "-C", "-f") for a in rest)
        if sub in ("config", "remote", "worktree", "stash", "reflog", "notes"):
            reads = ("list", "show", "-l", "--list", "-v", "--get", "--get-all", "--show-origin")
            return not (rest and rest[0] in reads) and not (sub in ("remote", "reflog") and not rest)
        return False

    def _is_branch(self, name: str) -> bool:
        head = _common_dir(self._main)          # the main checkout may itself be a worktree
        if (head / "refs" / "heads" / name).is_file():
            return True
        try:
            return f" refs/heads/{name}\n" in (head / "packed-refs").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
