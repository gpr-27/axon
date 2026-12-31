"""
Central on-disk layout for everything Axon persists.

All state lives under one home directory (default ``~/.axon``, override with
``AXON_HOME``), never inside the user's project unless they explicitly ask
(e.g. ``/init`` or a project-scoped memory/setting).

    ~/.axon/
      settings.json  config.toml  .env  mcp.json  AXON.md   user-level config & memory
      agents/  commands/  skills/  plugins/  rules/  output-styles/  user extensions
      history.jsonl                                       prompt history (all projects)
      usage.jsonl                                         every LLM call: tokens + cost
      mcp-auth.json  mcp-state.json  keybindings.json     MCP OAuth tokens (0600), MCP state, key bindings
      agent-memory/  plugin-data/  bin/  prompts/         subagent memory, plugin data, helpers, prompts
      logs/                                               axon.log, mcp-<server>.log
      cache/                                              regenerable scratch (reports, key checks)
      state/                                              small remembered choices (read_state/write_state) and Axon's own
                                                          bookkeeping: sign-ins, paired phones, trusted folders (state_path)
      README.md                                           generated guide to this folder
      backup/<timestamp>/                                 originals kept by migrations
      projects/index.json                                 every project: path, name, last opened
      projects/<project-key>/
        project.json  README.md  tips.json                workspace path, name, git, counts
        activity.jsonl                                    append-only journal of everything
        memory/MEMORY.md (+ topic files)                  auto memory for this project
        plans/                                            plan-mode files
        library/                                          every version of skills, agents, ...
        trash/<stamp>_<session-id>/                       deleted sessions (/restore brings
                                                          them back)
        sessions/<session-id>/                            EVERYTHING of one chat session:
          session.jsonl                                   full transcript: messages, tool calls,
                                                          results, usage, cost
          subagents/<n>.jsonl  (<n>.trace.jsonl)          subagent transcripts (and traces)
          screen.log                                      plain-text copy of the terminal
          trace.jsonl                                     per-turn traces
          images/  pastes/                                pasted images, large pastes
          outputs/                                        full tool / shell outputs that were
                                                          truncated for the model, background
                                                          shell logs
          checkpoints/<n>/  (rewound/)                    file snapshots for /rewind
          todos.json  exports/  debug.log                 todo list, /export files, debug log
        sessions/_unattached/                             fallback for artifacts written while
                                                          no session is active (images, pastes)

A session never spreads over several folders. Older layouts (flat ``sessions/<id>.jsonl`` plus
``traces/ outputs/ checkpoints/ todos/ screen/ exports/ debug/`` next to it) are still read and are
moved into the session folder once (see :mod:`axon.session.relayout`).

Everything here is private to the owner of the account: folders are 0700 and files 0600. That is what protects a
transcript (``session.jsonl``): it keeps the original text, secrets you typed included, because a resumed session
needs it. The journal is redacted.

Nothing is deleted automatically: ``cleanup_period_days`` defaults to 0 (keep forever).

``project_key`` is the resolved git root (or workspace) with every
non-alphanumeric character replaced by ``-`` (Claude-Code style), plus a short
hash of the path, so it is stable, human-readable, safe on Windows, macOS and
Linux, and different for ``my-app`` and ``my app``. Folders made before the hash
was added keep their name while they clearly belong to one project (see
:func:`project_key`).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()


_PRIVATE_HOMES: set[str] = set()      # homes whose own mode was checked by this process
_SECURED_HOMES: set[str] = set()      # homes secure_home() ran on in this process


def axon_home() -> Path:
    """Root directory for all Axon state (``AXON_HOME`` overrides ``~/.axon``)."""
    override = os.environ.get("AXON_HOME", "").strip()
    home = Path(os.path.expanduser(override)) if override else Path.home() / ".axon"
    if os.name != "nt" and str(home) not in _PRIVATE_HOMES:
        try:                               # whatever created it, and from every entry point
            if home.stat().st_mode & 0o077 and not _is_home_or_above(home):
                os.chmod(home, 0o700)
            _PRIVATE_HOMES.add(str(home))
        except FileNotFoundError:
            pass                           # not created yet: look again next time
        except OSError:
            _PRIVATE_HOMES.add(str(home))  # someone else's folder: its mode is not ours to change
    return home


def _in_home(path: Path) -> bool:
    home, p = axon_home(), Path(os.path.abspath(path))
    return any(p == h or h in p.parents for h in (Path(os.path.abspath(home)), Path(os.path.realpath(home))))


def make_dirs(path: Path) -> None:
    """Create a folder and its parents; below the Axon home they are private (0700). Raises OSError."""
    if _in_home(path):
        for d in reversed(path.parents):
            if not d.exists():
                d.mkdir(mode=0o700, exist_ok=True)
        path.mkdir(mode=0o700, exist_ok=True)
    else:
        path.mkdir(parents=True, exist_ok=True)


def ensure_dir(path: Path) -> Path:
    """:func:`make_dirs`, best effort."""
    try:
        make_dirs(path)
    except OSError:
        pass
    return path


def private_opener(path: str, flags: int) -> int:
    """``open(..., opener=private_opener)``: a file this creates below the Axon home is readable by its owner only."""
    return os.open(path, flags, 0o600 if _in_home(Path(path)) else 0o666)


def find_git_root(start: Path) -> Path | None:
    """The git repository ``start`` is in. A repository in your home folder or above it (dotfiles) is not a project:
    every folder below it would count as the same one."""
    try:
        cur = Path(start).resolve()
    except OSError:
        cur = Path(start)
    for d in (cur, *cur.parents):
        if (d / ".git").exists():
            return None if _is_home_or_above(d) else d
    return None


def _project_root(workspace: Path) -> Path:
    root = find_git_root(workspace) or Path(workspace)
    try:
        return root.resolve()
    except OSError:
        return root


def _plain_key(root: Path) -> str:
    """The folder name older versions used. Different paths can share it."""
    key = re.sub(r"[^A-Za-z0-9]", "-", str(root))
    if len(key) > 200:
        key = key[:200] + "-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return key


def _read_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _recorded_workspaces(folder: Path) -> set[str]:
    """The workspaces an older project folder was used from: project.json, the first line of each transcript (deleted
    sessions too) and the usage log."""
    found = {str(_read_object(folder / "project.json").get("workspace") or "")}
    for pattern in (f"sessions/*/{SESSION_FILE}", "sessions/*.jsonl", f"trash/*/{SESSION_FILE}"):
        for path in folder.glob(pattern):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    data = json.loads(f.readline(65536)).get("data")
                found.add(str(data.get("workspace") or ""))
            except (OSError, ValueError, AttributeError):
                continue                     # encrypted or damaged: it does not say
    try:
        with open(user_file("usage.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                if f'"{folder.name}"' in line:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("project") == folder.name:
                        found.add(str(rec.get("workspace") or ""))
    except OSError:
        pass                                 # no usage log yet
    return found - {""}


def _belongs_to(folder: Path, root: Path) -> bool:
    """True when an older project folder is known to be ``root``'s alone. Once it is, project.json says so ("root")."""
    owner = _read_object(folder / "project.json").get("root")
    if owner:
        return owner == str(root)
    if not folder.is_dir():
        return False
    ours = False
    for recorded in map(Path, _recorded_workspaces(folder)):
        inside = recorded == root or (root in recorded.parents and not _is_home_or_above(root))
        if inside:
            ours = True
        elif any(_plain_key(p) == folder.name for p in (recorded, *recorded.parents)):
            return False                     # two projects wrote here
    return ours


def project_key(workspace: Path) -> str:
    """Stable directory name for a workspace (git root if inside a repo). Every project has its own: the readable path
    plus a hash of it. A folder from before the hash is still used by the one project it belongs to; when it was shared,
    or does not say whose it is, nobody takes it over (see :func:`unclaimed_project_dir`)."""
    root = _project_root(workspace)
    plain = _plain_key(root)
    own = f"{plain[:200]}-{hashlib.sha256(str(root).encode('utf-8', 'surrogatepass')).hexdigest()[:10]}"
    projects = axon_home() / "projects"
    if not (projects / own).is_dir() and _belongs_to(projects / plain, root):
        return plain
    return own


def unclaimed_project_dir(workspace: Path) -> Path | None:
    """The older folder that may hold data of this project and of another one, so it was left alone; else None."""
    root = _project_root(workspace)
    folder = axon_home() / "projects" / _plain_key(root)
    if project_key(workspace) == folder.name or not folder.is_dir() or _read_object(folder / "project.json").get("root"):
        return None
    recorded = {Path(w) for w in _recorded_workspaces(folder)}
    return folder if not recorded or any(w == root or root in w.parents for w in recorded) else None


def project_dir(workspace: Path, create: bool = True) -> Path:
    d = axon_home() / "projects" / project_key(workspace)
    if create:
        if str(axon_home()) not in _SECURED_HOMES:
            secure_home()
        ensure_dir(d)
        meta = d / "project.json"
        known = _read_object(meta)
        if not known.get("root"):
            root = str(_project_root(workspace))
            known = {"workspace": root, "created": _now(), **known, "root": root}
            tmp = meta.with_name(f".{meta.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                with open(tmp, "w", encoding="utf-8", opener=private_opener) as f:
                    f.write(json.dumps(known, indent=2, ensure_ascii=False))
                os.replace(tmp, meta)
            except OSError:
                tmp.unlink(missing_ok=True)
    return d


def sessions_dir(workspace: Path, create: bool = True) -> Path:
    """Container of the per-session folders (``projects/<key>/sessions``)."""
    d = project_dir(workspace, create=create) / "sessions"
    return ensure_dir(d) if create else d


SESSION_FILE = "session.jsonl"
UNATTACHED = "_unattached"  # sessions/<this>/ holds artifacts written while no session is active
_SUB_RE = re.compile(r"^(?P<parent>.+)_sub_(?P<n>\d+)$")
_SID_RE = re.compile(r"[A-Za-z0-9_.\-]+")


def split_subagent_id(session_id: str) -> tuple[str, int | None]:
    """``("<parent>", <n>)`` for a subagent id ``<parent>_sub_<n>``, else ``(session_id, None)``."""
    m = _SUB_RE.match(str(session_id or ""))
    return (m.group("parent"), int(m.group("n"))) if m else (str(session_id or ""), None)


def _sid_dirname(session_id: str) -> str:
    sid = str(session_id or "")
    return sid if _SID_RE.fullmatch(sid) and sid not in (".", "..") else _safe_name(sid or UNATTACHED)


def transcript_path(sessions_root: Path, session_id: str) -> Path:
    """Pure path of a transcript under a ``sessions/`` folder: ``<id>/session.jsonl`` or, for a
    subagent id ``<parent>_sub_<n>``, ``<parent>/subagents/<n>.jsonl``."""
    parent, n = split_subagent_id(session_id)
    d = Path(sessions_root) / _sid_dirname(parent)
    return d / "subagents" / f"{n}.jsonl" if n is not None else d / SESSION_FILE


def session_dir(workspace: Path, session_id: str = "", create: bool = True) -> Path:
    """``projects/<key>/sessions/<session-id>/``: the one folder holding everything of a session.
    A subagent id maps to its parent's folder; an empty id to the active session (see
    :func:`set_active_session`), else to the ``_unattached`` fallback folder."""
    sid = split_subagent_id(session_id)[0] if session_id else ""
    if not sid:
        sid = active_session_id()
    d = sessions_dir(workspace, create=create) / _sid_dirname(sid or UNATTACHED)
    return ensure_dir(d) if create else d


def session_subdir(workspace: Path, session_id: str, name: str) -> Path:
    """``<session folder>/<name>/`` (created): images, pastes, outputs, checkpoints, exports."""
    return ensure_dir(session_dir(workspace, session_id) / name)


def session_file(workspace: Path, session_id: str, name: str) -> Path:
    """``<session folder>/<name>``: screen.log, trace.jsonl, todos.json, debug.log. Nothing is created
    (reading must not litter empty folders); writers create the parent."""
    return session_dir(workspace, session_id, create=False) / name


_ACTIVE: dict[str, str] = {"workspace": "", "session": ""}
_HERE = threading.local()             # .active: the (workspace, session) this thread works for; a server runs many chats at once


@contextlib.contextmanager
def for_session(workspace: Path | str, session_id: str) -> Iterator[None]:
    """What this thread stores in the block belongs to this session, whatever other threads open."""
    before, sid = getattr(_HERE, "active", None), split_subagent_id(session_id)[0]
    _HERE.active = (str(workspace), sid) if sid else before
    try:
        yield
    finally:
        _HERE.active = before


def set_active_session(workspace: Path | str, session_id: str) -> None:
    """Remember the chat session artifacts without an explicit id (pasted images, large pastes)
    belong to. Called by ``SessionStore`` whenever a session is opened."""
    sid = split_subagent_id(session_id)[0]
    if threading.current_thread() is not threading.main_thread():
        _HERE.active = (str(workspace), sid) if sid else None      # a server's thread goes on with this one; the terminal follows the process
    with _LOCK:
        _ACTIVE["workspace"] = str(workspace)
        _ACTIVE["session"] = sid


def _active() -> tuple[str, str]:
    return getattr(_HERE, "active", None) or (_ACTIVE["workspace"], _ACTIVE["session"])


def active_session_id() -> str:
    return _active()[1]


def active_session_subdir(name: str) -> Path:
    """``<active session folder>/<name>/`` for artifacts created without a session id (falls back
    to ``sessions/_unattached/<name>`` of the current directory's project)."""
    workspace, session = _active()
    return session_subdir(Path(workspace) if workspace else Path.cwd(), session, name)


def trace_path(workspace: Path, session_id: str) -> Path:
    """Per-turn trace file: ``<session>/trace.jsonl`` (subagents: ``<session>/subagents/<n>.trace.jsonl``)."""
    n = split_subagent_id(session_id)[1]
    if n is None:
        return session_file(workspace, session_id, "trace.jsonl")
    return session_file(workspace, session_id, f"subagents/{n}.trace.jsonl")


def checkpoints_dir(workspace: Path, session_id: str = "") -> Path:
    return session_subdir(workspace, session_id, "checkpoints")


def todos_path(workspace: Path, session_id: str) -> Path:
    """Todo list of a session: ``<session>/todos.json`` (subagents: ``<session>/subagents/<n>.todos.json``)."""
    n = split_subagent_id(session_id)[1]
    if n is None:
        return session_file(workspace, session_id, "todos.json")
    return session_file(workspace, session_id, f"subagents/{n}.todos.json")


def memory_dir(workspace: Path) -> Path:
    override = os.environ.get("AXON_AUTO_MEMORY_DIR", "").strip()
    if override:
        return ensure_dir(Path(os.path.expanduser(override)))
    return ensure_dir(project_dir(workspace) / "memory")


def project_subdir(workspace: Path | None, name: str) -> Path:
    """``projects/<key>/<name>`` for ``workspace`` (the current directory when None)."""
    ws = Path(workspace) if workspace is not None else Path.cwd()
    return ensure_dir(project_dir(ws) / name)


def outputs_dir(workspace: Path, session_id: str = "") -> Path:
    """Full tool/shell outputs that were truncated before reaching the model, and background
    shell logs: ``<session folder>/outputs``."""
    return session_subdir(workspace, session_id, "outputs")


def scratch_dir(workspace: Path, session_id: str, create: bool = True) -> Path:
    """``<session folder>/scratch``: temporary files the model writes without being asked. Goes away with the session.
    A link in its place is not a scratch folder: whoever grants access to it checks ``is_symlink()``."""
    d = session_dir(workspace, session_id, create=False) / "scratch"
    return ensure_dir(d) if create and not d.is_symlink() else d


def trash_dir(workspace: Path) -> Path:
    """Deleted sessions (moved here, never destroyed; /restore brings them back)."""
    return project_subdir(workspace, "trash")


def activity_path(workspace: Path) -> Path:
    """Append-only activity journal of a project (see axon.session.activity)."""
    return project_dir(Path(workspace)) / "activity.jsonl"


def _safe_name(name: str, limit: int = 120) -> str:
    out = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(name or "")).strip("._") or "item"
    return out[:limit]


def _readable(name: str, limit: int = 52) -> str:
    """A saved file's name from "tool what-it-was": short, safe on every system, and nothing that may be a secret."""
    from axon.session.activity import redact_text
    words: list[str] = []
    skip = False
    for token in re.split(r"""[\s;|&<>()`'"]+""", redact_text(str(name or ""))):
        if skip:
            skip = False
            continue
        if re.fullmatch(r"-[pu]|--?(?:password|passwd|token|secret|key|api-?key|user)", token, re.I):
            skip = True
            continue
        if token.startswith("-") or "=" in token or "@" in token:
            continue
        token = token.split("://", 1)[1].split("/")[0] if "://" in token else re.split(r"[\\/]", token.rstrip("\\/"))[-1]
        for word in re.split(r"[^A-Za-z0-9._]+", token):
            looks_random = any(len(p) >= 8 and re.search(r"\d", p) and re.search(r"[A-Za-z]", p) for p in re.split(r"[._]", word))
            if word and len(word) <= 40 and not looks_random:
                words.append(word)
    return "-".join(words).lower().removesuffix(".txt")[:limit].strip("-._") or "output"


_NUMBERING = threading.Lock()


def save_full_output(workspace: Path, session_id: str, name: str, text: str) -> Path | None:
    """Store a complete tool/shell output as ``sessions/<session>/outputs/<number>-<tool>-<what>.txt`` (``name`` is
    "tool what-it-was"; fsync'ed). Returns the path, or None when it could not be written."""
    try:
        d = outputs_dir(Path(workspace), session_id)
        base = _readable(name)
        with _NUMBERING:
            n = 1 + max((int(m.group(1)) for p in d.iterdir() if (m := re.match(r"(\d+)-", p.name))), default=0)
            while (path := d / f"{n:03d}-{base}.txt").exists():       # another process took the number
                n += 1
            with open(path, "x", encoding="utf-8", errors="replace", newline="", opener=private_opener) as f:
                f.write(text)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        return path
    except OSError:
        return None


def shell_log_path(folder: Path, shell_id: str) -> Path:
    """``shell-<id>.log``; a resumed session counts its shells from 1 again, so an earlier log is never reused."""
    path, n = folder / f"shell-{shell_id}.log", 2
    while path.exists():
        path = folder / f"shell-{shell_id}-{n}.log"
        n += 1
    return path


def relocate_recorded_path(path: str | Path) -> Path:
    """A path recorded in an old transcript (``.../outputs/<session>/<file>``) that has since been
    moved into its session folder (``.../sessions/<session>/outputs/<file>``); ``path`` itself when
    it still exists or is not such a path."""
    p = Path(path)
    if p.exists():
        return p
    parts = p.parts
    for i in range(len(parts) - 3, 0, -1):  # ... / outputs / <session> / <file...>
        if parts[i] == "outputs":
            cand = Path(*parts[:i]) / "sessions" / split_subagent_id(parts[i + 1])[0] / "outputs" / Path(*parts[i + 2:])
            if cand.exists():
                return cand
    return p


def logs_dir() -> Path:
    return ensure_dir(axon_home() / "logs")


def cache_dir(name: str = "") -> Path:
    d = axon_home() / "cache"
    return ensure_dir(d / name if name else d)


def user_file(name: str) -> Path:
    """A file directly under the Axon home (settings.json, .env, mcp.json, ...)."""
    return axon_home() / name


def user_ext_dir(kind: str) -> Path:
    """User-level extension dirs: agents, commands, skills, plugins, rules, output-styles."""
    return axon_home() / kind


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_line(path: Path, line: str, *, fsync: bool = True) -> None:
    """Append one line in append mode (safe with concurrent writers) and flush it.

    If the file does not end with a newline (a writer crashed mid-line), a newline is written
    first so the torn line stays isolated and this record is not glued onto it. Raises OSError."""
    data = line.rstrip("\n").encode("utf-8", errors="replace") + b"\n"
    with open(path, "a+b", buffering=0, opener=private_opener) as f:
        end = f.seek(0, os.SEEK_END)
        if end > 0:
            f.seek(end - 1)
            if f.read(1) != b"\n":
                data = b"\n" + data
        try:
            rest = memoryview(data)
            while rest:
                rest = rest[f.write(rest):]
        except OSError:                      # a full disk: take back the part that was written
            with contextlib.suppress(OSError):
                f.seek(end)
                if data.startswith(f.read()):
                    f.truncate(end)
            raise
        if fsync:
            try:
                os.fsync(f.fileno())
            except OSError:
                pass


def append_jsonl(path: Path, record: dict[str, Any], sealed: bool = False) -> None:
    """Thread-safe, crash-tolerant JSONL append (one fsync'd line per record)."""
    line = json.dumps(record, ensure_ascii=False, default=str)
    if sealed:
        from axon.session.crypto import seal
        line = seal(line)
    with _LOCK:
        ensure_dir(path.parent)
        try:
            append_line(path, line)
        except OSError:
            pass


def read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    """Read JSONL, skipping corrupt lines. ``limit`` keeps only the last N records."""
    out: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    if raw.startswith("ENC:"):
                        from axon.session.crypto import unseal
                        raw = unseal(raw) or ""
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out[-limit:] if limit else out


def record_usage(
    *,
    workspace: Path,
    session_id: str,
    model: str,
    source: str,
    usage: dict[str, int],
    cost: float,
    duration_s: float | None = None,
) -> None:
    """Global per-call usage log (~/.axon/usage.jsonl) used by /stats and /cost --all."""
    append_jsonl(user_file("usage.jsonl"), {
        "ts": _now(),
        "project": project_key(workspace),
        "workspace": str(workspace),
        "session": session_id,
        "model": model,
        "source": source,
        "usage": usage,
        "cost": round(float(cost), 8),
        "duration_s": duration_s,
    })


def history_project(path: Path | str) -> Path:
    """The folder a prompt belongs to: its git root, else the folder itself. Prompts typed in any chat
    of a project, from the root or from a subfolder, share one history.

    Without a project repository (see :func:`find_git_root`) a folder counts as its own project."""
    start = Path(path)
    return find_git_root(start) or start


def _is_home_or_above(folder: Path) -> bool:
    try:
        home = Path.home().resolve()
        return folder.resolve() in (home, *home.parents)
    except OSError:
        return False


def store_paste(text: str) -> str:
    """Keep a large pasted text once, by content, under pastes/. Returns its id (a hash prefix)."""
    paste_id = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]
    target = ensure_dir(axon_home() / "pastes") / f"{paste_id}.txt"
    if not target.exists():
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                from axon.session.crypto import seal
                f.write(seal(text))
        except OSError:
            pass
    return paste_id


def load_paste(paste_id: str) -> str | None:
    """The text stored by :func:`store_paste`, or None when it is gone."""
    if not re.fullmatch(r"[0-9a-f]{16}", paste_id or ""):
        return None
    for folder in (axon_home() / "pastes", axon_home() / "cache" / "pastes"):   # cache/: where older versions kept them
        try:
            from axon.session.crypto import unseal
            return unseal((folder / f"{paste_id}.txt").read_text(encoding="utf-8"))
        except OSError:
            continue
    return None


def record_history(workspace: Path, text: str, session_id: str = "", pastes: dict[int, str] | None = None) -> None:
    """Global prompt history (~/.axon/history.jsonl), tagged with the project root.

    *text* is what was typed, with ``[Pasted text #N +M lines]`` chips; *pastes* maps each chip number to its
    full text, which is stored once under pastes/ and only referenced from the history record."""
    if not text.strip():
        return
    record: dict[str, Any] = {"ts": _now(), "project": str(history_project(workspace)),
                              "session": session_id, "display": text}
    if pastes:
        record["pastes"] = {str(n): store_paste(content) for n, content in pastes.items()}
    append_jsonl(user_file("history.jsonl"), record, sealed=True)


# ---------------------------------------------------------------------------------------------
# What every entry of the home / project / session folders is. Drives the /storage tree, the
# "unknown entry" flags and the secret-file permissions; keep in step with render_home_readme().
# ---------------------------------------------------------------------------------------------

HOME_ENTRIES: dict[str, str] = {
    "README.md": "generated guide to this folder",
    "settings.json": "user settings", "settings.local.json": "user settings, machine-local",
    "config.toml": "provider, model and endpoint config", ".env": "API keys (owner-only)",
    "mcp.json": "MCP servers", "mcp-auth.json": "MCP OAuth tokens (owner-only)",
    "mcp-state.json": "MCP enable/disable state", "keybindings.json": "key bindings",
    "statusline.py": "custom status line", "AXON.md": "user-wide instructions",
    "MEMORIES.md": "everything Axon remembers, on one page", "memories.json": "the same for programs",
    "memory": "memories for every project, one file each", "rules": "user-wide rules", "agents": "user subagents",
    "commands": "user slash commands", "skills": "user skills", "plugins": "installed plugins",
    "plugin-data": "per-plugin data", "output-styles": "output styles", "prompts": "prompt snippets",
    "agent-memory": "subagent memory", "bin": "helper binaries", "history.jsonl": "every prompt typed",
    "pastes": "large pasted text from prompt history",
    "usage.jsonl": "every model call: tokens and cost", "logs": "axon and MCP logs",
    "cache": "regenerable scratch data", "state": "remembered choices and Axon's own bookkeeping: sign-ins, paired phones, trusted folders",
    "bug-reports": "saved bug reports", "backup": "originals kept by migrations",
    "projects": "per-project data",
    "run": "what the running chats are doing, and messages not sent yet (axon.db)",
    "memory.db": "index of what Axon remembers", "memory.db-shm": "part of memory.db while Axon runs",
    "memory.db-wal": "part of memory.db while Axon runs", "memory.lock": "lets one Axon at a time change the memory (empty)",
    "files": "list of files uploaded to a provider",
    "trash": "data of projects you cleaned up (axon projects trash)",
    "encryption.salt": "part of the key for encrypted chats: without it they cannot be read",
    "memory-trash": "earlier versions of global memories (/memory restore)",
    "memory-backup": "memory notes as they were before the first import", "memory-history": "every change to the global memory",
    "exports": "/memory export files", "vault.json": "saved keys (owner-only)", "vault.enc": "saved keys, encrypted (owner-only)",
    "vault-backup": "earlier copies of the saved keys (owner-only)",
    "vault-index.json": "names of the saved keys, no values",
    "loop.md": "your default prompt for /loop",
    "schedule": "scheduled tasks and their runs",
    "batches": "requests sent together as one batch, and their answers",
    "evals": "results of axon eval",
    "wt": "separate copies of your repository that subagents work in",
    "usage-backups": "copies of usage.jsonl from before you cleared it",
    "agents-history": "earlier versions of your subagents",
    "browser_native_host.sh": "what Chrome starts to reach Axon (Chrome knows it by this path)",
    "browser_native_host.bat": "what Chrome starts to reach Axon on Windows (Chrome knows it by this path)",
    "browser_native_host.json": "tells Chrome on Windows where that program is",
    "chrome": "the folder of Axon in Chrome that your browser loads: keep it here",
}
LEGACY_HOME_ENTRIES: dict[str, str] = {
    "sessions": "legacy flat transcripts (moved into projects/ at startup)",
    "history": "legacy plain-text prompt history",
    "images": "legacy pasted images", "paste-cache": "legacy large pastes",
    "debug": "legacy debug logs", "research": "legacy research notes",
    "traces": "legacy traces", "outputs": "legacy tool outputs", "checkpoints": "legacy checkpoints",
}
# Axon's own bookkeeping, kept in state/ so that the home folder holds what is yours. Older versions had it one level up.
MOVED_TO_STATE = ("browser_token", "browser_workspace", "browser_shots", "browser_chats", "browser_recipes", "browser_profile.json",
                  "browser_daemon.json", "browser_stopped", "dashboard-secret.json", "phone-devices.json", "phone-tls.pem",
                  "mode-notice-shown", "trusted-folders.json", "migrations")
LEGACY_HOME_ENTRIES.update(dict.fromkeys((*MOVED_TO_STATE, "phone-devices.json.lock"), "moves to state/"))
# An older Axon that still ran during the move writes these in the old place again when somebody revokes a phone or signs
# out everywhere there. That must count here too, so of these two the file written last is used.
_LAST_WRITTEN_COUNTS = ("dashboard-secret.json", "phone-devices.json")
PROJECT_ENTRIES: dict[str, str] = {
    "project.json": "name, workspace, git", "README.md": "generated guide", "tips.json": "cached tips",
    "activity.jsonl": "append-only journal", "sessions": "one folder per chat session",
    "memory": "auto memory", "plans": "plan-mode files", "trash": "deleted sessions (restorable)",
    "library": "every version of skills, agents, commands, memory",
    "semindex": "search index of your code", "archived.json": "chats you archived in the app",
    "traces": "legacy traces", "outputs": "legacy tool outputs", "checkpoints": "legacy checkpoints", "todos": "legacy todo lists",
    "screen": "legacy terminal copies", "exports": "legacy /export files", "debug": "legacy debug logs",
    "worktrees": "legacy copies of the repository that subagents worked in",
}
SESSION_ENTRIES: dict[str, str] = {
    "session.jsonl": "the whole chat; Axon needs it to open the chat again", "subagents": "subagent transcripts and traces",
    "screen.log": "terminal copy", "trace.jsonl": "per-turn traces", "outputs": "full tool/shell outputs",
    "checkpoints": "file snapshots for /rewind", "scratch": "the model's temporary files", "images": "pasted images", "pastes": "large pastes",
    "attachments": "files you gave this chat; index.json lists every upload and the message it went with",
    "writer.lease": "which process is writing this session",
    "writer.lease.lock": "lets one process at a time take the writer lease (empty)",
    "todos.json": "todo list", "exports": "/export files", "debug.log": "--debug log",
    "legacy": "files kept by relayout when names clashed",
    "README.md": "generated guide to this chat",
    "chat.json": "the same facts as the guide, for programs",
    "children": "commands of this chat that are still running, so they can be stopped after a crash",
    "web-events.jsonl": "what the app showed, to show it again", "web-events-blobs": "large parts of web-events.jsonl",
    "agent_pins.json": "which version of a subagent this chat uses",
    "dropped": "tool results you took out of the conversation with /context",
}
# Headings of /storage, in the order of the home README. A name in none of them is listed under "Everything else".
HOME_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Your chats", ("projects", "history.jsonl", "pastes", "trash", "usage.jsonl", "usage-backups", "files", "sessions")),
    ("What ran in the background", ("logs", "run", "schedule", "batches", "wt", "evals")),
    ("Memory", ("MEMORIES.md", "memories.json", "memory", "memory.db", "memory.db-shm", "memory.db-wal", "memory.lock", "memory-trash", "memory-backup",
                "memory-history", "agent-memory", "exports")),
    ("Your settings", ("settings.json", "settings.local.json", "config.toml", "keybindings.json", "statusline.py",
                       "AXON.md", "rules", "agents", "commands", "skills", "plugins", "output-styles", "prompts", "mcp.json", "loop.md")),
    ("Keys and sign-ins", (".env", "mcp-auth.json", "vault.json", "vault.enc", "vault-index.json", "vault-backup", "encryption.salt",
                           "browser_token", "dashboard-secret.json", "phone-devices.json", "phone-devices.json.lock", "phone-tls.pem",
                           "browser_profile.json")),
)
# Every file Axon keeps a key, token or sign-in in, relative to the home folder. This is the only such list: the path
# checks, the search tools, the sandbox and the file modes all read it, so add a new secret file here and nowhere else.
# The names without state/ stay: an older version may still write them.
SECRET_HOME_FILES = (".env", "mcp-auth.json", "settings.local.json", "browser_token", "dashboard-secret.json",
                     "vault.json", "vault.enc", "browser_profile.json", "plugins/secrets.json", "phone-devices.json", "phone-tls.pem",
                     "state/browser_token", "state/dashboard-secret.json", "state/browser_profile.json", "state/phone-devices.json",
                     "state/phone-tls.pem")
SECRET_HOME_DIRS = ("vault-backup",)
# Settings the agent may need to read or change. They count as secret only while a key is written in them.
KEYED_HOME_FILES = ("settings.json", "config.toml", "mcp.json")
_SECRET_TMP_STEMS = (".dash-secret", "browser_profile")      # temporary names that do not start with the file's own name

# A value that only says where a secret is, or stands in for one: ${X}, $X, os.environ[...], <...>, changeme.
NOT_A_SECRET = (r"(?!\$\{|\$\(|\$(?-i:[A-Z_]{2,})\b|<|\*{3}|(?-i:os\.(?:environ|getenv)|process\.env|getenv\(|ENV\[)|vault:"
                r"|change[-_]?me\b|your[-_])")
# user:password@ in a template such as postgres://user:password@host
NOT_A_TEMPLATE = r"(?!(?<=://user:)password@|(?<=://username:)password@)"

# Key and token formats that are recognisable on their own.
SECRET_FORMATS = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:sk-[A-Za-z0-9_\-]{16,}|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}|whsec_[A-Za-z0-9+/=]{16,}|npm_[A-Za-z0-9]{30,}"
    r"|ya29\.[A-Za-z0-9_\-]{20,}|pypi-[A-Za-z0-9_\-]{16,}|xapp-[A-Za-z0-9\-]{10,}|xox[abeprs]-[A-Za-z0-9\-]{10,}|gsk_[A-Za-z0-9]{20,}"
    r"|AIza[0-9A-Za-z_\-]{30,}|AQ\.[0-9A-Za-z_\-]{30,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|glpat-[A-Za-z0-9_\-]{20,}|hf_[A-Za-z0-9]{30,}"
    r"|AKIA[0-9A-Z]{16}\b|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})")
_KEY_NAME = r"(?:api|access|private|secret|signing)[_-]?key|secret|token|passwo?r?d|passphrase|credential|authorization|cookie"
_KEY_FIELD = re.compile(rf"(?i)(?:{_KEY_NAME}|[_-]key$|^key$|^auth$)")
_KEY_FIELD_NOT = re.compile(r"(?i)(?:helper|_?env|_?var|_?file|_?path|_?url)$")        # apiKeyHelper, key_env: where a key is, not a key
_KEY_IN_TEXT = re.compile(rf"(?i)(?:{_KEY_NAME})[\"']?\s*[=:]\s*[\"']?(?!\$|vault:)[^\s\"'$&,}}]{{6,}}|\bbearer\s+(?!\$)\S{{8,}}|://[^/\s:@$]+:[^@\s/$]{{3,}}@")
_KEY_REFERENCE = re.compile(r"(?i)^\s*(?:bearer\s+|basic\s+|token\s+)?(?:\$\{[^}]*\}|\$\w+|vault:\S+)?\s*$")


def secret_home_kind(rel: str) -> str:
    """"always", "keyed" (secret only while it holds a key) or "" for a path relative to the home folder, with ``/``
    separators. Temporary and backup copies (``.env.x1y2``, ``.vault.json.x.tmp``, ``mcp-auth.json~``) count as the file."""
    rel = rel.strip("/")
    if any(rel == d or rel.startswith(d + "/") for d in SECRET_HOME_DIRS):
        return "always"
    folder, _, name = rel.rpartition("/")
    if folder in ("", "state") and name.startswith(tuple(f"{stem}." for stem in _SECRET_TMP_STEMS)):
        return "always"
    for kind, files in (("always", SECRET_HOME_FILES), ("keyed", KEYED_HOME_FILES)):
        for f in files:
            in_folder, _, base = f.rpartition("/")
            if folder == in_folder and (name == base or name.startswith((f"{base}.", f".{base}.", f"{base}~"))):
                return kind
    return ""


def secret_home_regexes() -> list[str]:
    """The always-secret names of :func:`secret_home_kind` as regular expressions relative to the home folder."""
    out = [re.escape(d) + "(/.*)?" for d in SECRET_HOME_DIRS]
    out += ["(state/)?" + re.escape(stem) + r"\.[^/]*" for stem in _SECRET_TMP_STEMS]
    for f in SECRET_HOME_FILES:
        folder, _, base = f.rpartition("/")
        lead = re.escape(folder) + "/" if folder else ""
        out += [lead + re.escape(base) + "([.~][^/]*)?", lead + r"\." + re.escape(base) + r"\.[^/]*"]
    return out


def _value_holds_key(value: Any, field: str = "") -> bool:
    if isinstance(value, dict):
        return any(_value_holds_key(v, str(k)) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        after_flag = ""
        for v in value:                  # ["--api-key", "abc"]: the flag names what follows it
            if _value_holds_key(v, field) or (after_flag and _value_holds_key(v, after_flag)):
                return True
            after_flag = v.lstrip("-") if isinstance(v, str) and v.startswith("-") and "=" not in v else ""
        return False
    if not isinstance(value, str) or _KEY_REFERENCE.match(value):
        return False
    if SECRET_FORMATS.search(value) or _KEY_IN_TEXT.search(value):
        return True
    return len(value.strip()) >= 6 and bool(_KEY_FIELD.search(field)) and not _KEY_FIELD_NOT.search(field)


def holds_key(path: Path) -> bool:
    """True when a settings file has a key, token or password written in it (a ``${VAR}`` or ``vault:`` reference is not
    one). A file that exists and cannot be read or is very large counts as holding one."""
    try:
        with open(path, "rb") as f:
            raw = f.read(4_000_001)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if len(raw) > 4_000_000:
        return True
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        try:
            try:
                import tomllib  # type: ignore[import-not-found]
            except ModuleNotFoundError:  # Python 3.10
                import tomli as tomllib  # type: ignore[no-redef]
            data = tomllib.loads(text)
        except ValueError:               # half-written or broken: judge it as plain text
            return bool(SECRET_FORMATS.search(text) or _KEY_IN_TEXT.search(text))
    return _value_holds_key(data)


def state_dir() -> Path:
    """``~/.axon/state``: small remembered choices (last model, dismissed hints, ...)."""
    return ensure_dir(axon_home() / "state")


def state_path(name: str) -> Path:
    """``state/<name>`` for one of :data:`MOVED_TO_STATE`. What is still in the old place, the home folder itself, is moved
    first with one rename, so it is never half there. When it cannot be moved, or a link is involved, the old path is
    returned: nobody is signed out or asked for trust again because of the move. The new place wins when both exist."""
    home = axon_home()
    old, new = home / name, home / "state" / name
    if (home / "state").is_symlink() or _is_home_or_above(home):     # AXON_HOME=~ : a "migrations" there may be yours
        return old
    if os.path.lexists(new):
        with contextlib.suppress(OSError):
            if name in _LAST_WRITTEN_COUNTS and old.is_file() and not old.is_symlink() and old.stat().st_mtime > new.stat().st_mtime:
                os.replace(old, new)
        return new
    if old.is_symlink():
        return old
    state_dir()
    if os.path.lexists(old):
        try:
            os.replace(old, new)
        except OSError:
            return new if os.path.lexists(new) else old     # another Axon was faster, or it stays where it is
    return new


def _drop_old_phone_lock() -> None:
    """The empty lock file of the old place, once the phones have moved and nobody holds it."""
    home = axon_home()
    lock = home / "phone-devices.json.lock"
    if os.path.lexists(home / "phone-devices.json") or not os.path.lexists(lock):
        return
    with contextlib.suppress(ImportError, OSError):
        import fcntl
        fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.fstat(fd).st_size:
                lock.unlink()
        finally:
            os.close(fd)


def read_state(name: str, default: Any = None) -> Any:
    """JSON value remembered under ``state/<name>.json`` (``default`` when missing or unreadable)."""
    try:
        return json.loads((axon_home() / "state" / f"{_safe_name(name)}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_state(name: str, value: Any) -> bool:
    """Remember ``value`` under ``state/<name>.json`` atomically. False when it could not be written."""
    path = state_dir() / f"{_safe_name(name)}.json"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", opener=private_opener) as f:
            f.write(json.dumps(value, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        tmp.unlink(missing_ok=True)
        return False


@contextlib.contextmanager
def one_writer() -> Iterator[None]:
    """Around reading a settings file, changing it and writing it back: the terminal, the page and the Chrome panel share
    these files, and without this the slower one puts back what the other had just changed. Not to be nested."""
    from axon.session import lease
    with lease._exclusive(state_dir()):
        yield


_PRIVATE_MARKER = "private-files-v1.done"


def _tighten_tree(home: Path) -> list[str]:
    """Take group and other permissions off everything below ``home``; the owner's own bits stay. Symlinks are not
    followed and hard links are left alone, because both can lead to a file outside. Git worktrees keep their modes: they
    are your code, and the folder above them is closed."""
    changed: list[str] = []
    for folder, dirs, files, fd in os.fwalk(home, follow_symlinks=False):
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        if mode & 0o077:
            os.fchmod(fd, mode & ~0o077)
            changed.append(folder)
        rel = Path(folder).relative_to(home).parts
        dirs[:] = [d for d in dirs if not (d == "wt" and not rel) and not (d == "worktrees" and rel[:1] == ("projects",) and len(rel) == 2)]
        for name in files:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or not st.st_mode & 0o077 or st.st_nlink > 1:
                    continue
                f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    if os.path.samestat(os.fstat(f), st):
                        os.fchmod(f, stat.S_IMODE(st.st_mode) & ~0o077)
                        changed.append(os.path.join(folder, name))
                finally:
                    os.close(f)
            except OSError:
                continue                 # gone, or not ours: the closed home folder still covers it
    return changed


def secure_home() -> list[str]:
    """Owner-only permissions for the home folder: itself and the secret files at every start, everything below it once
    (new files are created private). Returns what was changed. No-op on Windows; never raises."""
    changed: list[str] = []
    if os.name == "nt":
        return changed
    home = axon_home()
    _SECURED_HOMES.add(str(home))
    whole = not _is_home_or_above(home)        # AXON_HOME=~ : only our own files, not your home folder
    targets: list[tuple[Path, int]] = [(home, 0o700)] if whole else []
    targets += [(home / "state", 0o700)] if whole else []
    targets += [(home / n, 0o600) for n in (*SECRET_HOME_FILES, *KEYED_HOME_FILES)]
    for p, mode in targets:
        try:
            if p.is_symlink() and p != home:
                continue                       # the file it leads to is yours; `/storage` still says when others can read it
            if p.exists() and p.stat().st_mode & 0o077:  # only ever tighten, never loosen
                os.chmod(p, mode)
                changed.append(str(p))
        except OSError:
            pass
    if whole and home.is_dir() and not (marker := state_path("migrations") / _PRIVATE_MARKER).exists():
        try:
            changed += [p for p in _tighten_tree(home) if p not in changed]
            ensure_dir(marker.parent)
            marker.write_text(_now(), encoding="utf-8")
            os.chmod(marker, 0o600)
        except OSError:
            pass                               # tried again at the next start
    return changed


def ensure_home_layout() -> None:
    """Create the always-present folders (logs, cache, state), move bookkeeping of older versions into state/ and tighten
    secret permissions."""
    for sub in ("logs", "cache", "state"):
        ensure_dir(axon_home() / sub)
    for name in MOVED_TO_STATE:
        state_path(name)
    _drop_old_phone_lock()
    secure_home()


def _tree_size(p: Path) -> tuple[int, int]:
    if p.is_symlink():
        return 0, 0
    try:
        if p.is_file():
            return p.stat().st_size, 1
    except OSError:
        return 0, 0
    size = count = 0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file() and not f.is_symlink():
                    size += f.stat().st_size
                    count += 1
            except OSError:
                pass
    except OSError:
        pass
    return size, count


def _classify(name: str, known: dict[str, str], legacy: dict[str, str] | None) -> tuple[str, str]:
    """Return (status, note) for one folder entry: known, legacy, temp or unknown."""
    if name.endswith(".tmp") or name.endswith(".migrating"):
        return "temp", "leftover temporary file"
    if name in known:
        return "known", known[name]
    if legacy and name in legacy:
        return "legacy", legacy[name]
    if name.startswith("_"):
        return "known", "internal folder"
    return "unknown", "not created by Axon"


def _entries(d: Path, known: dict[str, str], legacy: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """One row per child of ``d`` with its size and classification."""
    try:
        children = sorted(d.iterdir(), key=lambda x: x.name.lower())
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for child in children:
        status, note = _classify(child.name, known, legacy)
        size, files = _tree_size(child)
        rows.append({"name": child.name, "path": str(child), "dir": child.is_dir(), "bytes": size,
                     "files": files, "status": status, "note": note})
    return rows


def _session_orphans(sessions_root: Path) -> list[dict[str, Any]]:
    """Unknown or temp entries inside the session folders of one project."""
    orphans: list[dict[str, Any]] = []
    if not sessions_root.is_dir():
        return orphans
    for session in sorted(x for x in sessions_root.iterdir() if x.is_dir()):
        for row in _entries(session, SESSION_ENTRIES):
            if row["status"] in ("unknown", "temp"):
                orphans.append(dict(row, session=session.name))
    return orphans


def chat_title(folder: Path) -> str:
    """The title of the chat in a session folder, else its first prompt, as one printable line; "" when unreadable."""
    from axon.session.activity import redact_text
    from axon.session.store import _scan
    try:
        s = _scan(folder / SESSION_FILE, "")
    except Exception:
        return ""
    line = " ".join(redact_text(s.custom_title or s.first_prompt).split())
    return "".join(c for c in line if c.isprintable())[:60]


_CHATS_SHOWN = 20


def _project_row(project: Path) -> dict[str, Any]:
    size, files = _tree_size(project)
    chats: list[tuple[float, Path]] = []
    with contextlib.suppress(OSError):
        for f in (project / "sessions").glob(f"[!_.]*/{SESSION_FILE}"):
            chats.append((f.stat().st_mtime, f.parent))
    chats.sort(reverse=True)
    orphans = [dict(o, title=chat_title(project / "sessions" / o["session"])) for o in _session_orphans(project / "sessions")]
    return {"key": project.name, "path": str(project), "bytes": size, "files": files,
            "entries": _entries(project, PROJECT_ENTRIES), "session_orphans": orphans,
            "chats": [{"id": d.name, "title": chat_title(d), "bytes": _tree_size(d)[0]} for _, d in chats[:_CHATS_SHOWN]],
            "older_chats": max(0, len(chats) - _CHATS_SHOWN)}


def _exposed_secrets(home: Path) -> list[str]:
    """Secret files that other users can read (always empty on Windows)."""
    exposed: list[str] = []
    if os.name == "nt":
        return exposed
    for name in SECRET_HOME_FILES:
        path = home / name
        try:
            if path.is_file() and path.stat().st_mode & 0o077:
                exposed.append(str(path))
        except OSError:
            pass
    return exposed


def storage_tree() -> dict[str, Any]:
    """Everything under the Axon home with sizes; each entry is marked known, legacy, temp or
    unknown (an orphan). Also lists secret files readable by others."""
    home = axon_home()
    top = _entries(home, HOME_ENTRIES, LEGACY_HOME_ENTRIES)
    projects_root = home / "projects"
    project_dirs: list[Path] = []
    if projects_root.is_dir():
        project_dirs = sorted(x for x in projects_root.iterdir() if x.is_dir())
    return {"home": str(home), "entries": top, "projects": [_project_row(p) for p in project_dirs],
            "exposed_secrets": _exposed_secrets(home), "bytes": sum(r["bytes"] for r in top)}


def _fmt_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


_STATUS_FLAGS = {"unknown": "  [UNKNOWN - not created by Axon]", "legacy": "  [legacy]", "temp": "  [temp leftover]"}


def _entry_line(row: dict[str, Any], indent: str, width: int) -> str:
    name = row["name"] + ("/" if row["dir"] else "")
    flag = _STATUS_FLAGS.get(row["status"], "")
    return f"{indent}{name:<{width}} {_fmt_bytes(row['bytes']):>9}  {row['note']}{flag}"


def _project_lines(project: dict[str, Any]) -> list[str]:
    lines = [f"  projects/{project['key']}  ({_fmt_bytes(project['bytes'])}, {project['files']} files)"]
    lines += [_entry_line(row, "    ", 20) for row in project["entries"]]
    lines += [f"    sessions/{c['id']}  {_fmt_bytes(c['bytes'])}  {c['title']}".rstrip() for c in project["chats"]]
    if project["older_chats"]:
        lines.append(f"    and {project['older_chats']} older chats")
    for row in project["session_orphans"]:
        flag = _STATUS_FLAGS.get(row["status"], "")
        title = f"  ({row['title']})" if row["title"] else ""
        lines.append(f"    sessions/{row['session']}/{row['name']}  {_fmt_bytes(row['bytes'])}{flag}{title}")
    return lines


def render_storage_tree(tree: dict[str, Any] | None = None) -> str:
    """Plain text for ``/storage`` and ``/doctor``: what is in the Axon home, under the headings of its README."""
    t = tree if tree is not None else storage_tree()
    lines = [f"{t['home']}  ({_fmt_bytes(t['bytes'])})"]
    group_of = {name: heading for heading, names in HOME_GROUPS for name in names}
    for heading in (*(h for h, _ in HOME_GROUPS), "Everything else"):
        body = [_entry_line(row, "  ", 22) for row in t["entries"] if group_of.get(row["name"], "Everything else") == heading]
        if heading == "Your chats":
            for project in t["projects"]:
                body += _project_lines(project)
        if body:
            lines += ["", heading, *body]
    for path in t["exposed_secrets"]:
        lines.append(f"! {path} is readable by other users - run: chmod 600 {path}")
    return "\n".join(lines)


_SUMMARY_ALWAYS = ("projects", "logs", "cache", "usage.jsonl", "history.jsonl")


def storage_summary() -> list[dict[str, Any]]:
    """Sizes of every top-level entry of the Axon home (for /status, /doctor and /stats). The main
    areas are listed even when they do not exist yet."""
    home = axon_home()
    rows = _entries(home, HOME_ENTRIES, LEGACY_HOME_ENTRIES)
    present = {r["name"] for r in rows}
    for name in _SUMMARY_ALWAYS:
        if name not in present:
            rows.append({"name": name, "path": str(home / name), "dir": False, "bytes": 0, "files": 0,
                         "status": "known", "note": HOME_ENTRIES[name]})
    return rows


def _newest_mtime(d: Path) -> float:
    try:
        return max((x.stat().st_mtime for x in d.rglob("*")), default=d.stat().st_mtime)
    except OSError:
        return time.time()


_CLEANED_KEPT_S = 30 * 86400


def _clean_away(item: Path, project: Path) -> bool:
    """An old chat goes to its project's trash, the way :meth:`SessionStore.delete_session` puts one there."""
    sid = item.name.removesuffix(".jsonl")
    dest = project / "trash" / f"{time.strftime('%Y%m%d-%H%M%S')}_{sid}"
    try:
        make_dirs(dest)
        with open(dest / "manifest.json", "w", encoding="utf-8", opener=private_opener) as f:   # first: no chat without its way back
            json.dump({"session_id": sid, "title": "", "deleted_at": time.time(), "by": "cleanup",
                       "items": [{"from": str(item), "to": f"00_{item.name}"}]}, f, ensure_ascii=False)
        os.rename(item, dest / f"00_{item.name}")
        return True
    except OSError:
        with contextlib.suppress(OSError):          # the chat stays where it was
            (dest / "manifest.json").unlink()
            dest.rmdir()
        return False


def _keep_chat(item: Path) -> bool:
    """Starred, named by you, open somewhere, or not readable now: age is no reason to put it away."""
    from axon.session import lease
    from axon.session.store import _scan
    try:
        if item.is_dir() and lease.holder(item):
            return True
        file = item / SESSION_FILE if item.is_dir() else item
        s = _scan(file, "") if file.is_file() else None
    except Exception:
        return True
    return s is not None and bool(s.starred or s.named)


def prune_old(days: int = 30) -> int:
    """Move chats without a new message for ``days`` to their project's trash (``/restore`` brings one back), and delete
    those that such a clean-up put there more than 30 days ago. Starred and named chats and open ones stay.
    ``days <= 0`` keeps everything. Returns the number of files and folders put away or deleted. Only runs when the user
    opted in (cleanup_period_days > 0) or explicitly; the activity journal, memory and chats you deleted yourself are
    never pruned."""
    import shutil
    try:
        days = int(days or 0)
    except (TypeError, ValueError):
        return 0
    if days <= 0:
        return 0
    now = time.time()
    cutoff = now - days * 86400
    removed = 0
    root = axon_home() / "projects"

    def old(p: Path) -> bool:
        try:
            return (_newest_mtime(p) if p.is_dir() else p.stat().st_mtime) < cutoff
        except OSError:
            return False

    if root.is_dir():
        for manifest in root.glob("*/trash/*/manifest.json"):
            meta = _read_object(manifest)
            if meta.get("by") == "cleanup" and float(meta.get("deleted_at") or now) < now - _CLEANED_KEPT_S:
                shutil.rmtree(manifest.parent, ignore_errors=True)
                removed += 1
        for pattern in ("*/sessions/*", "*/sessions/*.jsonl"):
            for item in list(root.glob(pattern)):                 # a folder is as old as its newest file
                if item.is_dir() != (pattern == "*/sessions/*") or item.name.startswith("_") or not old(item) or _keep_chat(item):
                    continue
                removed += _clean_away(item, item.parent.parent)
        for pattern in ("*/traces/*.jsonl", "*/todos/*.json"):    # flat layout: no chat, only what belonged to one
            for f in list(root.glob(pattern)):
                if old(f):
                    with contextlib.suppress(OSError):
                        f.unlink()
                        removed += 1
        for d in list(root.glob("*/checkpoints/*")):
            if d.is_dir() and old(d):
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    paste = axon_home() / "paste-cache"
    if paste.is_dir():
        for f in list(paste.iterdir()):
            if f.is_file() and old(f):
                with contextlib.suppress(OSError):
                    f.unlink()
                    removed += 1
    return removed


_PRUNE_STAMP = "last-cleanup"


def prune_on_startup(days: int = 0, min_interval_s: float = 86400.0) -> int:
    """Run :func:`prune_old` at most once per ``min_interval_s`` (stamp file in the cache dir).
    ``days <= 0`` (the default) never deletes anything."""
    try:
        if int(days or 0) <= 0:
            return 0
    except (TypeError, ValueError):
        return 0
    stamp = cache_dir() / _PRUNE_STAMP
    try:
        if stamp.is_file() and time.time() - stamp.stat().st_mtime < min_interval_s:
            return 0
    except OSError:
        pass
    removed = prune_old(days)
    if removed:
        from axon import notices
        notices.post(f"Chats without a new message for {days} days were put in the trash, as your setting \"Keep sessions for\" says. "
                     "Starred and named ones stayed. /restore lists them; after 30 days they are deleted.")
    try:
        stamp.write_text(_now(), encoding="utf-8")
    except OSError:
        pass
    return removed


__all__ = [
    "axon_home", "ensure_dir", "find_git_root", "project_key", "project_dir", "unclaimed_project_dir", "sessions_dir",
    "session_dir", "session_subdir", "session_file", "transcript_path", "split_subagent_id",
    "set_active_session", "for_session", "active_session_id", "active_session_subdir", "trace_path", "todos_path",
    "SESSION_FILE", "UNATTACHED", "checkpoints_dir", "memory_dir", "logs_dir", "cache_dir",
    "user_file", "user_ext_dir", "append_jsonl", "append_line", "read_jsonl", "record_usage",
    "project_subdir", "outputs_dir", "scratch_dir", "trash_dir", "activity_path", "save_full_output", "shell_log_path",
    "record_history", "storage_summary", "prune_old", "prune_on_startup",
    "HOME_ENTRIES", "LEGACY_HOME_ENTRIES", "PROJECT_ENTRIES", "SESSION_ENTRIES", "SECRET_HOME_FILES", "make_dirs", "private_opener",
    "state_dir", "state_path", "MOVED_TO_STATE", "read_state", "write_state", "secure_home", "ensure_home_layout", "storage_tree",
    "render_storage_tree",
]
