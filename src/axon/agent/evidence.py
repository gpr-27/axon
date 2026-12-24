"""What a turn changed and what checked it, recorded from tool results only, never from the model's words.

The agent loop reports every executed tool call (``record``). The ledger keeps the files that changed and the checks that
ran (test, build, lint, type check, language-server diagnostics) with their exit status, in one order, so it can say
whether a check covered the state after the last edit. ``finish`` turns that into one short line for every view,
``goal_blocker`` keeps goal mode from accepting "done" over a failed check, ``handoff`` carries a subagent's facts to the
lead. No model call is made and nothing here raises into a turn.
"""
from __future__ import annotations

import itertools
import logging
import re
import shlex
import threading
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any

from axon.untrusted import unwrap

_log = logging.getLogger(__name__)
_order = itertools.count(1)        # one sequence for every agent in the process, so merged facts keep their real order
_lock = threading.RLock()

RECORD = "verification"            # session record type
PASSED, FAILED, UNCLEAR, HIDDEN, RUNNING = "passed", "failed", "unclear", "hidden", "running"
MAX_GOAL_BLOCKS = 2                # times goal mode sends the model back for a failed check before it gives up

_DOC_EXT = {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc"}
_DOC_NAMES = {"license", "licence", "copying", "notice", "authors", "changelog", "readme"}
_NOT_DOCS = re.compile(r"^(requirements|constraints).*\.txt$|^cmakelists\.txt$", re.I)
_CODE_EXT = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".h",
             ".cc", ".cpp", ".hpp", ".rb", ".php", ".swift", ".cs"}


@dataclass
class Change:
    seq: int
    path: str


@dataclass
class Check:
    seq: int
    label: str                     # the command as it is shown
    kind: str                      # test | build | lint | type check | diagnostics
    status: str                    # PASSED | FAILED | UNCLEAR | HIDDEN | RUNNING
    code: int | None = None
    target: str = ""               # diagnostics: the one file it looked at


@dataclass
class Ledger:
    changes: list[Change] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    pending: list[Any] = field(default_factory=list)       # a background subagent's facts that arrived between turns
    background: dict[str, int] = field(default_factory=dict)   # background shell id -> sequence number at its start
    active: bool = False
    blocks: int = 0                # goal mode sent the model back this often in this turn
    blocked_on: str = ""           # the check it was sent back for

    def add(self, items: list[Any]) -> None:
        self.changes += [i for i in items if isinstance(i, Change)]
        self.checks += [i for i in items if isinstance(i, Check)]


def ledger(agent: Any) -> Ledger:
    with _lock:
        led = getattr(agent, "_evidence", None)
        if not isinstance(led, Ledger):
            led = agent._evidence = Ledger()
        return led


# ─── which commands are checks ──────────────────────────────────────────────

_NEUTRAL = {"cd", "pushd", "popd", "echo", "printf", "export", "set", "unset", "source", ".", "true", "pwd", "ls",
            "cat", "head", "tail", "grep", "rg", "wc", "tee", "sort", "uniq", "sleep", ":", "exit"}
_PREFIXES = {"time", "nice", "nohup", "command", "exec", "env", "xvfb-run", "do", "then", "else", "stdbuf"}
_RUNNERS = {"uv", "poetry", "pdm", "hatch", "pipenv", "rye"}          # "<runner> run <command>"
_NOT_RUNNING = {"--help", "--version", "-h", "-V", "--collect-only", "--co", "--listTests", "--list-tests", "--dry-run",
                "--just-print", "--showConfig", "--show-config", "--init", "--watch", "--watchAll"}
_MUTATES = {"--fix", "--write", "--fix-only", "--unsafe-fixes"}
_SIMPLE = {"pytest": "test", "py.test": "test", "tox": "test", "nox": "test", "nosetests": "test", "jest": "test",
           "vitest": "test", "mocha": "test", "ava": "test", "ctest": "test", "mypy": "type check",
           "pyright": "type check", "basedpyright": "type check", "tsc": "type check", "vue-tsc": "type check",
           "flake8": "lint", "pylint": "lint", "pyflakes": "lint", "eslint": "lint", "golangci-lint": "lint",
           "shellcheck": "lint", "javac": "build", "rustc": "build", "webpack": "build"}
_SUB = {"go": {"test": "test", "vet": "lint", "build": "build"},
        "cargo": {"test": "test", "nextest": "test", "check": "type check", "build": "build", "clippy": "lint"},
        "ruff": {"check": "lint"}, "ty": {"check": "type check"}, "biome": {"check": "lint", "lint": "lint", "ci": "lint"},
        "deno": {"test": "test", "check": "type check", "lint": "lint"}, "vite": {"build": "build"},
        "next": {"build": "build", "lint": "lint"}, "playwright": {"test": "test"},
        "dotnet": {"test": "test", "build": "build"}, "swift": {"test": "test", "build": "build"}}
_SCRIPT = {"test": "test", "tests": "test", "build": "build", "compile": "build", "lint": "lint",
           "typecheck": "type check", "type-check": "type check", "tsc": "type check", "check": "lint"}


def _strip_shell_text(command: str) -> str:
    """The command without heredoc bodies and comments, with unquoted newlines turned into ``;``."""
    lines, out, end = command.replace("\\\n", " ").split("\n"), [], ""
    for line in lines:
        if end:
            if line.strip() == end:
                end = ""
            continue
        m = re.search(r"<<-?\s*(['\"]?)(\w+)\1", line)
        if m:
            end = m.group(2)
            line = line[:m.start()] + line[m.end():]
        out.append(line)
    text, quote, buf, i = "\n".join(out), "", [], 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\" and quote == '"':
                buf.append(text[i:i + 2])
                i += 2
                continue
            quote = "" if c == quote else quote
        elif c == "\\":
            buf.append(text[i:i + 2])
            i += 2
            continue
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|("):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
            continue
        elif c == "\n":
            c = " ; "
        buf.append(c)
        i += 1
    return "".join(buf)


def _segments(command: str) -> list[tuple[list[str], str]]:
    """``[(words, operator that follows)]``. Redirections are dropped."""
    lex = shlex.shlex(_strip_shell_text(command), posix=True, punctuation_chars=True)
    lex.whitespace_split, lex.commenters = True, ""
    out: list[tuple[list[str], str]] = []
    words: list[str] = []
    skip = False
    for tok in lex:
        if tok and set(tok) <= set("();<>|&"):
            if "<" in tok or ">" in tok:
                if words and words[-1].isdigit():
                    words.pop()
                skip = True
                continue
            op = tok.replace("(", "").replace(")", "")
            if op and words:
                out.append((words, op))
                words = []
            continue
        if skip:
            skip = False
            continue
        words.append(tok)
    if words:
        out.append((words, ""))
    return out


def _name(word: str) -> str:
    return PurePath(word.replace("\\", "/")).name


def _script_kind(script: str) -> str:
    return _SCRIPT.get(re.split(r"[:_]", script)[0], "")


def _kind(words: list[str], depth: int = 0) -> str:
    """test | build | lint | type check when these words run a check, else ''."""
    w = list(words)
    while w:
        head = _name(w[0])
        if re.match(r"^[A-Za-z_]\w*=", w[0]) or head in _PREFIXES:
            w = w[1:]
        elif head == "timeout" and len(w) > 1:
            w = w[1:]
            while w and (w[0].startswith("-") or re.match(r"^[\d.]+[smhd]?$", w[0])):
                w = w[1:]
        elif head in _RUNNERS and w[1:2] == ["run"] or head in ("pnpm", "npm", "bundle") and w[1:2] == ["exec"]:
            w = w[2:]
            while w and w[0].startswith("-"):
                w = w[2:] if w[0] in ("--with", "--python", "-p", "--project", "--directory", "--group", "--extra") else w[1:]
        elif head in ("npx", "bunx", "pnpx", "uvx"):
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1:]
        else:
            break
    if not w:
        return ""
    cmd, args = _name(w[0]).removesuffix(".exe").removesuffix(".cmd"), w[1:]
    if cmd in ("bash", "sh", "zsh") and depth < 2:
        i = next((n for n, a in enumerate(args) if a.startswith("-") and a.endswith("c")), -1)
        if 0 <= i < len(args) - 1:
            inner = _analyse(args[i + 1], depth + 1)
            found = [s for s in inner if s[0]]
            return found[-1][0] if found and not any(s[2] for s in inner) else ""
    if _NOT_RUNNING.intersection(args):
        return ""
    if re.match(r"^(python[\d.]*|pypy3?|\$\{?PY(THON)?\}?)$", cmd):
        if "-m" in args:
            rest = args[args.index("-m") + 1:]
            if not rest:
                return ""
            if rest[0] in ("unittest", "pytest"):
                return "test"
            if rest[0] in ("compileall", "py_compile"):
                return "build"
            return _kind(rest, depth)
        script = next((a for a in args if not a.startswith("-")), "")
        base = _name(script)
        if base == "manage.py" and "test" in args:
            return "test"
        return "test" if re.match(r"^(test_.*|.*_test)\.py$", base) else ""
    plain = [a for a in args if not a.startswith("-") and not re.match(r"^\w+=", a)]
    sub = plain[0] if plain else ""
    if cmd in ("npm", "pnpm", "yarn", "bun"):
        if sub in ("run", "run-script"):
            return _script_kind(plain[1]) if len(plain) > 1 else ""
        if sub in ("test", "t", "tst"):
            return "test"
        if cmd == "npm":
            return ""
        return _script_kind(sub) or _kind(args[args.index(sub):], depth) if sub else ""
    if cmd in ("make", "gmake", "just"):
        if "-n" in args or "-q" in args:
            return ""
        if not plain:
            return "build" if cmd != "just" else ""
        kinds = [_script_kind(t) or ("build" if t == "all" else "test" if t == "verify" else "") for t in plain]
        return next((k for k in kinds if k), "")
    if cmd in ("mvn", "mvnw", "gradle", "gradlew"):
        goals = {g.rsplit(":", 1)[-1] for g in plain}
        skipped = any(a.startswith("-DskipTests") or a.startswith("-Dmaven.test.skip") for a in args)
        if goals & {"test", "check", "verify", "package", "install"} and not skipped:
            return "test"
        build = goals & {"compile", "package", "install", "verify", "build", "assemble", "test-compile", "compileJava"}
        return "build" if build else ("lint" if "lint" in goals else "")
    if cmd == "cmake":
        return "build" if "--build" in args else ""
    if cmd == "ninja":
        return "build" if not sub or _script_kind(sub) else ""
    if cmd == "node":
        return "test" if "--test" in args else ("build" if "--check" in args else "")
    if cmd == "prettier":
        return "lint" if "--check" in args or "-c" in args else ""
    if cmd == "black":
        return "lint" if "--check" in args else ""
    if cmd == "cargo" and "--no-run" in args:
        return "build"
    if cmd == "tsc" and ("-v" in args or "--clean" in args):
        return ""
    if cmd in _SIMPLE:
        return _SIMPLE[cmd]
    return _SUB.get(cmd, {}).get(sub, "")


def _analyse(command: str, depth: int = 0) -> list[tuple[str, list[str], bool, str]]:
    """Per segment: ``(kind, words, exit status hidden, operator)``."""
    segs = _segments(command)
    errexit = any(w[0] == "set" and any(a.startswith("-") and "e" in a for a in w[1:]) for w, _ in segs)
    pipefail = any(w[0] == "set" and "pipefail" in w for w, _ in segs)
    # `||`, or a line that redefines a command or its exit status: what the check returned cannot be read off the line
    either = any(op == "||" or w[0] in ("alias", "trap", "function") or w[1:2] == ["{"] for w, op in segs)
    out = []
    for i, (words, op) in enumerate(segs):
        kind = "" if words[0] in ("!", "if", "while", "until") else _kind(words, depth)
        hidden = False
        if kind:
            hidden = either or "--exit-zero" in words
            for j in range(i, len(segs)):
                follow = segs[j][1]
                if j == len(segs) - 1 and follow in (";", ""):
                    break
                if follow in (";", ";;") and not errexit or follow == "&" or follow in ("|", "|&") and not pipefail:
                    hidden = True
        out.append((kind, words, hidden, op))
    return out


def _label(words: list[str]) -> str:
    w = list(words)
    while w and (re.match(r"^[A-Za-z_]\w*=", w[0]) or w[0] in ("do", "then")):
        w = w[1:]
    if w and ("/" in w[0] or "\\" in w[0]):
        w[0] = _name(w[0])
    text = " ".join(w)
    try:
        from axon.features.memory_files import redact
        text = redact(text)
    except Exception:
        _log.debug("could not redact a check label", exc_info=True)
        text = _name(w[0]) if w else "check"
    return text if len(text) <= 60 else text[:57] + "..."


# ─── recording ──────────────────────────────────────────────────────────────

_FAILED_EXIT = re.compile(r"^\(?Command exited with (?:non-zero )?code (-?\d+)")
_SHELL_HEAD = re.compile(r"^\[([\w-]+)\] (running|exited with code (-?\d+)) · \d+s · (.*)")
_PATCH_FILE = re.compile(r"^(?:\+\+\+|---) (?:[ab]/)?([^\t\n]+)", re.M)


def is_document(path: str) -> bool:
    name = _name(str(path)).lower()
    if _NOT_DOCS.match(name):
        return False
    suffix = PurePath(name).suffix
    return suffix in _DOC_EXT or (not suffix and name in _DOC_NAMES)


def _written(tool: str, args: dict[str, Any]) -> list[str]:
    path = next((str(args[k]) for k in ("path", "file_path", "notebook_path") if args.get(k)), "")
    if path or tool != "Patch":
        return [path or "a file"]
    found = [p.strip() for p in _PATCH_FILE.findall(str(args.get("patch") or "")) if p.strip() != "/dev/null"]
    return list(dict.fromkeys(found)) or ["a file"]


def _shell(led: Ledger, args: dict[str, Any], content: str, is_error: bool, changed: list[str]) -> list[Any]:
    command = str(args.get("command") or args.get("cmd") or "")
    try:
        segs = _analyse(command)
    except ValueError:                      # unbalanced quotes: not a command whose result can be read
        segs = []
    checks = [s for s in segs if s[0]]
    if not checks:
        return [Change(next(_order), p) for p in changed]
    other = [i for i, (kind, words, _, _) in enumerate(segs) if not kind and words[0] not in _NEUTRAL]
    last = max(i for i, s in enumerate(segs) if s[0])
    mutates = any(_MUTATES.intersection(words) for _, words, _, _ in checks)
    before = changed if mutates or any(i < last for i in other) else []
    after = changed if any(i > last for i in other) else []
    out: list[Any] = [Change(next(_order), p) for p in before]
    started = 0
    if args.get("run_in_background"):
        m = re.match(r"Started background shell (\S+)", content)
        if m and not is_error:
            started = led.background[m.group(1)] = next(_order)
        status, code = RUNNING, None
    else:
        failed = _FAILED_EXIT.match(content)
        code = int(failed.group(1)) if failed else 0
        if failed:                          # before is_error: a failed command may be reported as an error too
            status = UNCLEAR if other else FAILED      # with other commands in the line, which one failed is unknown
        elif is_error:                      # timed out, or it never started
            status, code = UNCLEAR, None
        else:
            status = PASSED
    visible = [s for s in checks if not s[2]]
    if visible:
        label = " && ".join(_label(s[1]) for s in visible)
        out.append(Check(next(_order), label, visible[-1][0], status, code))
    if len(visible) < len(checks):
        start = next(i for i, s in enumerate(segs) if s[0] and s[2])
        end = next((i for i in range(start, len(segs)) if segs[i][3] != "|"), len(segs) - 1)
        shown = " | ".join(_label(segs[i][1]) for i in range(start, end + 1))
        out.append(Check(next(_order), shown, segs[start][0], HIDDEN))
    if started:
        for item in out:
            if isinstance(item, Check):
                item.seq = started          # the result, read later, takes this place
    return out + [Change(next(_order), p) for p in after]


def _facts(led: Ledger, tool: str, args: dict[str, Any], content: str, is_error: bool, changes: Any) -> list[Any]:
    if tool in ("Write", "Edit", "MultiEdit", "Patch", "NotebookEdit"):
        out: list[Any] = [] if is_error else [Change(next(_order), p) for p in _written(tool, args)]
        m = re.search(r"\[Language server: (\d+) new error\(s\) in (.+?) after this change\]", content)
        if m and not is_error:
            out.append(Check(next(_order), f"language server diagnostics of {m.group(2)}", "diagnostics", FAILED,
                             target=m.group(2)))
        return out
    if tool == "CheckpointUndo":
        return [] if is_error else [Change(next(_order), "files restored from a checkpoint")]
    if tool == "LSP" and args.get("action") == "diagnostics" and not is_error:
        path = str(args.get("path") or args.get("file_path") or "")
        m = re.match(r"\d+ diagnostic\(s\), (\d+) error\(s\)", content)
        if not (m or content.startswith("No diagnostics for ")):
            return []
        status = FAILED if m and int(m.group(1)) else PASSED
        return [Check(next(_order), f"language server diagnostics of {_name(path)}", "diagnostics", status, target=path)]
    if tool == "Bash":
        return _shell(led, args, content, is_error, [c.path for c in changes or ()])
    if tool == "BashOutput":                # a failed command may be reported as an error: its first line decides
        m = _SHELL_HEAD.match(content)
        if not m or m.group(2) == "running" or m.group(1) not in led.background:
            return []
        started = led.background.pop(m.group(1))
        done = _shell(led, {"command": m.group(4)}, "" if m.group(3) == "0" else
                      f"Command exited with non-zero code {m.group(3)}.", False, [])
        for item in done:
            item.seq = started              # it saw the files as they were when it started
        return done
    return []


def record(agent: Any, tool: str, args: Any, content: Any, is_error: bool, changes: Any = ()) -> None:
    """One executed tool call. A refused call never ran and is not reported here."""
    try:
        led = ledger(agent)
        with _lock:
            # the model's copy is marked as outside text; the exit status is read off the first line of the real one
            led.add(_facts(led, tool, args if isinstance(args, dict) else {}, unwrap(str(content)), bool(is_error), changes))
    except Exception:
        _log.warning("could not record what a %s call did", tool, exc_info=True)


# ─── reading the ledger ─────────────────────────────────────────────────────

def _state(led: Ledger) -> dict[str, Any]:
    with _lock:
        code = [c for c in led.changes if not is_document(c.path)]
        last = max((c.seq for c in code), default=0)
        latest: dict[str, Check] = {}
        for c in sorted(led.checks, key=lambda c: (c.seq, c.status != RUNNING)):
            if c.seq > last:
                latest[c.label] = c
        files = list(dict.fromkeys(c.path for c in code))
    checks = list(latest.values())
    failed = [c for c in checks if c.status == FAILED]
    passed = [c for c in checks if c.status == PASSED]
    if passed and all(c.kind == "diagnostics" for c in passed):     # a diagnostics run speaks for one file only
        seen = {_name(c.target) for c in passed}
        if any(PurePath(p).suffix.lower() in _CODE_EXT and _name(p) not in seen for p in files):
            passed = []
    return {"files": files, "failed": failed, "passed": passed, "other": [c for c in checks if c.status not in (PASSED, FAILED)],
            "earlier": bool(led.checks)}


def _named(checks: list[Check], exit_code: bool = False) -> str:
    out = [f"`{c.label}`" + (f" (exit {c.code})" if exit_code and c.code else "") for c in checks[-3:]]
    more = len(checks) - len(out)
    return ", ".join(out) + (f" and {more} more" if more else "")


def summary(led: Ledger) -> dict[str, Any] | None:
    """``{"state": "passed"|"failed"|"unchecked", "text", "files", "checks"}``, or None for a turn without changes
    (documentation and text files do not count)."""
    s = _state(led)
    if not s["files"]:
        return None
    n = len(s["files"])
    changed = f"{n} file{'' if n == 1 else 's'}"
    if s["failed"]:
        state, text = "failed", f"Check failed after the last change: {_named(s['failed'], True)}."
    elif s["passed"]:
        state, text = "passed", f"Checked after the last change: {_named(s['passed'])} passed."
    else:
        state = "unchecked"
        by = {c.status: c for c in s["other"]}
        if HIDDEN in by:
            why = f"the exit status of `{by[HIDDEN].label}` is hidden, so it does not count"
        elif RUNNING in by:
            why = f"`{by[RUNNING].label}` has no result yet"
        elif UNCLEAR in by:
            why = f"`{by[UNCLEAR].label}` gave no clear result"
        else:
            why = "no check ran after the last change" if s["earlier"] else "no check ran"
        text = f"Changed {changed}, not checked: {why}."
    return {"state": state, "text": text, "files": s["files"][:50],
            "checks": [{"command": c.label, "kind": c.kind, "status": c.status, "exit_code": c.code}
                       for c in s["failed"] + s["passed"] + s["other"]]}


def line_text(data: Any) -> str:
    """The one line of a stored or live summary ('' when there is nothing to say)."""
    return str(data.get("text") or "") if isinstance(data, dict) else ""


# ─── the turn ───────────────────────────────────────────────────────────────

def start_turn(agent: Any) -> None:
    """A subagent's ledger runs over all its turns (resumes, late messages) until ``handoff`` takes it."""
    try:
        led = ledger(agent)
        with _lock:
            if not getattr(agent, "is_subagent", False):
                # A check still failing carries over: an earlier turn's failure does not vanish while nothing changes.
                led.checks = _state(led)["failed"]
                led.changes = []
                led.blocks, led.blocked_on = 0, ""
                pending, led.pending = led.pending, []
                led.add(pending)
            led.active = True
    except Exception:
        _log.warning("could not start the turn's evidence", exc_info=True)


def finish(agent: Any) -> dict[str, Any] | None:
    """The main agent's line for this turn, also written to the transcript once."""
    try:
        if getattr(agent, "is_subagent", False):
            return None
        led = ledger(agent)
        data = summary(led)
        led.active = False
    except Exception:
        _log.warning("could not summarise the turn's evidence", exc_info=True)
        return None
    if data:
        try:
            agent.session.append(RECORD, data)
        except Exception:
            _log.warning("could not save the verification line", exc_info=True)
    return data


def handoff(sub: Any, lead: Any) -> str:
    """A subagent ended: give its facts to the lead's ledger and return them as text for the report ('' when it
    changed and checked nothing). Work in an isolated worktree is reported but not counted: the lead's files did not change."""
    try:
        led = ledger(sub)
        with _lock:
            items: list[Any] = [*led.changes, *led.checks]
            data = summary(led)
            checks = _state(led)
            led.changes, led.checks = [], []
            if not items:
                return ""
            same = str(getattr(sub.settings, "workspace", "")) == str(getattr(lead.settings, "workspace", ""))
            if same:
                main = ledger(lead)
                main.add(items) if main.active else main.pending.extend(items)
        if data:
            names = ", ".join(data["files"][:8]) + (" ..." if len(data["files"]) > 8 else "")
            text = f"Changed: {names}. {data['text']}"
        elif checks["failed"]:
            text = f"Check failed: {_named(checks['failed'], True)}."
        elif checks["passed"]:
            text = f"Check passed: {_named(checks['passed'])}. No code files changed."
        else:
            return ""
        where = "" if same else " (in its own worktree)"
        return f"[Recorded by Axon from tool results{where}: {text}]"
    except Exception:
        _log.warning("could not hand over a subagent's evidence", exc_info=True)
        return ""


# ─── goal mode ──────────────────────────────────────────────────────────────

def goal_blocker(agent: Any) -> str:
    """What is missing before "done" can be accepted ('' when nothing blocks): a check that failed after the last
    change, or one the model was already sent back for that has not passed since."""
    try:
        led = ledger(agent)
        s = _state(led)
        if s["failed"]:
            led.blocked_on = s["failed"][-1].label
            code = s["failed"][-1].code
            return (f"`{led.blocked_on}` failed" + (f" with exit code {code}" if code else "")
                    + " after the last change. It must be fixed and run again until it passes")
        if led.blocked_on and not any(c.label == led.blocked_on for c in s["passed"]):
            return f"`{led.blocked_on}` failed earlier and has not passed since the last change. Run it again"
        return ""
    except Exception:
        _log.warning("could not check the evidence for the goal", exc_info=True)
        return ""
