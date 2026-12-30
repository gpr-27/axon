"""
Append-only JSONL session persistence and transcript recovery.

File format: one JSON object per line ``{"type", "timestamp", "data"}`` (optionally
encrypted as ``ENC:v1:...`` when AXON_SESSION_PASSPHRASE is set). A new transcript
starts with a ``session_meta`` record naming the workspace, so listings can be
scoped per project; older transcripts without it are shown everywhere.

Robustness:
- every line is parsed independently - corrupt / truncated lines are skipped;
- appends are fsync'ed and start on a fresh line even after a torn (crashed) write;
  whole-file writes go through :func:`atomic_write_text`
  (temp file + ``os.replace`` with a retry loop for Windows sharing violations);
- listing metadata is cached per file on (mtime_ns, size), so re-opening the
  session switcher only re-reads transcripts that changed;
- every session owns one folder, ``projects/<key>/sessions/<id>/`` (``session.jsonl``,
  ``subagents/<n>.jsonl``, trace, screen log, outputs, checkpoints, todos ... see
  :mod:`axon.storage`); transcripts of the older flat layout (``sessions/<id>.jsonl``) are still
  read and are moved into their folder when the session is opened (:mod:`axon.session.relayout`);
- deleting a session moves its whole folder to ``projects/<key>/trash/`` -
  :meth:`SessionStore.restore_session` brings it back.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from axon.context.messages import split_notices, without_notices
from axon import storage
from axon.storage import axon_home as _axon_home
from axon.errors import AxonError
from axon.agent.state import INTERRUPTED_RESULT, Conversation, answer_open_calls
from axon.providers.base import AssistantTurn, ToolResultBlock, Usage
from axon.session.ledger import Ledger

_IS_WINDOWS = sys.platform == "win32"
_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.4)
_CONTENT_TYPES = ("user_message", "assistant_turn", "tool_results")
# Notes about a session, not part of its conversation. One such line does no harm in a session another process is
# writing, and lists let you rename, tag and star a chat that is open elsewhere.
_LABEL_TYPES = ("session_rename", "session_tag", "session_star", "session_archive")
_LEGACY_ERROR_PREFIX = "[Provider error:"


def _is_legacy_error_turn(data: Any) -> bool:
    """Older versions saved a failed model call as a fake assistant message "[Provider error: ...]"."""
    return (isinstance(data, dict) and not data.get("tool_uses") and not data.get("usage")
            and str(data.get("text") or "").startswith(_LEGACY_ERROR_PREFIX))


# ─── File helpers ───────────────────────────────────────────────────────────

def _retry(fn: Any) -> Any:
    """Run ``fn`` retrying on PermissionError (Windows AV / indexer file locks)."""
    last: Exception | None = None
    for delay in (0.0,) + _RETRY_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            return fn()
        except PermissionError as e:  # pragma: no cover - timing dependent
            last = e
    assert last is not None
    raise last


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8") -> None:
    """Write ``text`` atomically: temp file in the same dir, fsync, ``os.replace``."""
    target = Path(path)
    if target.is_symlink() and storage._in_home(target):       # a settings file kept with your dotfiles stays a link
        target = Path(os.path.realpath(target))
    storage.make_dirs(target.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        with contextlib.suppress(OSError):
            if not storage._in_home(target):
                os.chmod(tmp, target.stat().st_mode & 0o777)    # a file of yours stays as readable as it was
        _retry(lambda: os.replace(tmp, target))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json_object_strict(path: str | Path) -> dict:
    """The JSON object in ``path`` ({} when the file does not exist). Raises ValueError when it is
    unreadable or not an object, so a writer never replaces the user's data with an empty file."""
    import json
    target = Path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError) as e:
        raise ValueError(f"{target} is not valid JSON ({e}); fix it by hand: Axon will not overwrite it") from e
    if not isinstance(data, dict):
        raise ValueError(f"{target} is not a JSON object; fix it by hand: Axon will not overwrite it")
    return data


class ChatNotSavedError(AxonError, OSError):
    """A record of the chat could not be written; nothing of it is in the file."""


def _append_line(path: Path, line: str) -> None:
    from axon.storage import append_line
    _retry(lambda: append_line(path, line, fsync=True))


@contextlib.contextmanager
def _say_why(path: Path) -> Iterator[None]:
    try:
        yield
    except OSError as e:
        why, todo = {errno.ENOSPC: ("the disk is full", "Free some space"), errno.EDQUOT: ("your disk quota is used up", "Free some space"),
                     errno.EROFS: ("the disk is read-only", "Make it writable"),
                     errno.EACCES: (f"Axon may not write to {path}", "Correct its permissions"),
                     }.get(e.errno or 0, (f"{e.strerror or e}", "Correct that"))
        raise ChatNotSavedError(f"The chat could not be saved: {why}. {todo}, then send your message again.") from e


def _encode_line(path: Path, entry: dict[str, Any]) -> str:
    from axon.session.crypto import transcript_line
    return transcript_line(path, json.dumps(entry, ensure_ascii=False, default=str))


def _unlink(path: Path) -> bool:
    try:
        _retry(path.unlink)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def is_temp_workspace(workspace: Path) -> bool:
    """True when the workspace lives in the OS temp directory (tests, scratch runs)."""
    try:
        from axon.permissions.paths import is_within
    except Exception:  # pragma: no cover
        return False
    roots = {tempfile.gettempdir()}
    if not _IS_WINDOWS:
        roots.update({"/tmp", "/private/tmp", "/var/folders", "/private/var/folders"})
    return any(is_within(r, workspace) for r in roots if os.path.isdir(r))


def default_session_dir(workspace: Path) -> Path:
    """Per-project directory holding the session folders: ~/.axon/projects/<project>/sessions."""
    try:
        from axon import storage
        return storage.sessions_dir(Path(workspace))
    except Exception:
        return _axon_home() / "sessions"


def legacy_session_dirs(workspace: Path) -> list[Path]:
    """Older locations that are still read (never written): ~/.axon/sessions and the
    former temp-workspace sibling directory."""
    dirs = [_axon_home() / "sessions"]
    try:
        from axon import storage
        dirs.insert(0, storage.axon_home() / "sessions")
    except Exception:
        pass
    out: list[Path] = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def _norm_ws(p: str | Path) -> str:
    try:
        s = str(Path(p).resolve())
    except (OSError, RuntimeError):
        s = str(p)
    return os.path.normcase(s)


def iter_records(path: Path, passphrase: str | None = None, damaged: list[str] | None = None) -> Iterator[dict[str, Any]]:
    """Yield decoded records from a transcript, skipping blank/corrupt/undecryptable lines (``damaged`` collects those that
    are not JSON)."""
    from axon.session.crypto import read_lines
    for line in read_lines(path, passphrase):
        try:
            entry = json.loads(line)
        except ValueError:
            if damaged is not None:
                damaged.append(line[:80])
            continue
        if isinstance(entry, dict):
            yield entry


def close_open_calls(transcript: Path, notes: dict[str, str]) -> bool:
    """The process that wrote *transcript* died in the middle of a batch of tool calls: write a result for each call that has
    none, so that the conversation can go on. A result that was saved early is used as it is; any other call gets its text
    from *notes*, or the one that says it may have run. Nothing is run. False, and nothing written, when a process holds the session."""
    from axon.session import lease
    folder = lease.folder_for(transcript)
    with lease._exclusive(folder):                   # nobody can open the session between the look and the write
        if lease.holder(folder) is not None:
            return False
        calls: list[str] = []
        early: dict[str, dict[str, Any]] = {}
        for entry in iter_records(transcript):
            t, data = entry.get("type"), entry.get("data")
            if t == "assistant_turn" and isinstance(data, dict):
                calls, early = [str(u["id"]) for u in data.get("tool_uses") or [] if isinstance(u, dict) and u.get("id")], {}
            elif t == "tool_result_early" and isinstance(data, dict) and data.get("tool_use_id"):
                early[str(data["tool_use_id"])] = data
            elif t in ("tool_results", "user_message", "compaction", "rewind"):
                calls = []
        if calls:
            results = [{"tool_use_id": i, "content": early[i].get("content", ""), "is_error": bool(early[i].get("is_error"))} if i in early else
                       {"tool_use_id": i, "content": notes.get(i, INTERRUPTED_RESULT), "is_error": True} for i in calls]
            _append_line(transcript, _encode_line(transcript, {"type": "tool_results", "timestamp": time.time(), "data": results}))
    return True


def _drop_unasked_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Without tool results whose call is gone (its line was damaged): a provider refuses the whole chat for one of them."""
    calls: set[str] = set()
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if m.get("role") == "assistant":
            calls.update(str(b.get("id")) for b in blocks if b.get("type") == "tool_use")
            calls.update(str(c.get("id")) for c in m.get("tool_calls") or [] if isinstance(c, dict))
        elif m.get("role") == "tool" and str(m.get("tool_call_id")) not in calls:
            continue
        elif any(b.get("type") == "tool_result" and str(b.get("tool_use_id")) not in calls for b in blocks):
            m = {**m, "content": [b for b in blocks if b.get("type") != "tool_result" or str(b.get("tool_use_id")) in calls]}
            if not m["content"]:
                continue
        out.append(m)
    return out


def is_user_prompt(m: dict[str, Any]) -> bool:
    """A message the user typed (not a tool-result carrier)."""
    if m.get("role") != "user":
        return False
    c = m.get("content")
    if isinstance(c, str):
        return bool(without_notices(c).strip())
    if isinstance(c, list):
        kinds = {b.get("type") for b in c if isinstance(b, dict)}
        text = "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        if text and not without_notices(text) and "image" not in kinds:     # Axon's own notice, nobody's words
            return False
        return "tool_result" not in kinds and bool(kinds & {"text", "image"})
    return False


# ─── Pricing ────────────────────────────────────────────────────────────────

def _usage_from(d: dict[str, Any]) -> Usage:
    def _i(k: str) -> int:
        try:
            return int(d.get(k, 0) or 0)
        except (TypeError, ValueError):
            return 0
    return Usage(input=_i("input"), output=_i("output"), cache_read=_i("cache_read"),
                 cache_write=_i("cache_write"), reasoning=_i("reasoning"),
                 cache_write_1h=min(_i("cache_write_1h"), _i("cache_write")))


def estimate_cost(model: str | None, usage: Usage) -> float:
    """USD cost of one call. Uses axon.providers.pricing when the model is known,
    else a conservative $3/$15 per-1M estimate (cache read 0.2x, write 1.25x)."""
    if model:
        try:
            from axon.providers.pricing import cost_for
            return float(cost_for(model, usage))
        except Exception:
            try:
                from axon.providers.registry import PRICING
                if model in PRICING:
                    p = PRICING[model]
                    i, o = float(p.get("input", 0)), float(p.get("output", 0))
                    cr = float(p.get("cache_read", i * 0.2))
                    cw = float(p.get("cache_write", i * 1.25))
                    unc = max(0, usage.input - usage.cache_read - usage.cache_write)
                    return (unc * i + usage.cache_read * cr + usage.cache_write * cw + usage.output * o) / 1_000_000
            except Exception:
                pass
    unc = max(0, usage.input - usage.cache_read - usage.cache_write)
    return (unc * 3.0 + usage.cache_read * 0.6 + usage.cache_write * 3.75 + usage.output * 15.0) / 1_000_000


def _ledger_record(ledger: Ledger, model: str, usage: Usage, source: str) -> None:
    try:
        ledger.record(model, usage, source=source)  # type: ignore[call-arg]
    except TypeError:
        ledger.record(model, usage, tag=source)


# ─── Listing metadata ───────────────────────────────────────────────────────

@dataclass
class SessionMeta:
    session_id: str
    created_at: float
    model: str
    message_count: int
    path: Path
    first_prompt: str = "New Session"
    total_tokens: int = 0
    total_cost: float = 0.0
    is_starred: bool = False
    tags: list[str] = field(default_factory=list)
    archived: bool = False
    workspace: str = ""               # the project folder it was started in; for a list of all projects
    prompts: list[str] = field(default_factory=list)      # for a preview: your first messages (up to 8), whole
    first_answer: str = ""
    last_message: str = ""


@dataclass
class DashboardSession:
    id: str
    title: str
    last_message: str
    status: str  # "needs_input", "working", "completed"
    updated_at: float
    is_current: bool
    path: Path
    total_tokens: int = 0
    message_count: int = 0
    tags: list[str] = field(default_factory=list)
    is_starred: bool = False
    total_cost: float = 0.0
    archived: bool = False


@dataclass
class _Summary:
    workspace: str | None = None
    model: str = "unknown"
    count: int = 0
    custom_title: str | None = None
    named: bool = False               # the title is yours, not one Axon wrote
    first_prompt: str = ""
    user_prompts: list[str] = field(default_factory=list)
    first_assistant: str = ""
    last_msg: str = ""
    last_type: str = ""
    last_stop: str = ""
    tags: list[str] = field(default_factory=list)
    starred: bool = False
    archived: bool = False
    tokens: int = 0
    cost: float = 0.0


_CHIPS_RE = re.compile(r"\[(?:Image #\d+|File #\d+: ([^\],]*)[^\]]*|Pasted text #\d+[^\]]*)\][ \t]*")


def without_chips(text: str) -> str:
    """The words of a message without the marks of what was attached; the names of the files when there are no words."""
    return _CHIPS_RE.sub("", text).strip() or ", ".join(dict.fromkeys(m.group(1) or "Picture" for m in _CHIPS_RE.finditer(text)))


def clean_session_topic(text: str) -> str:
    """Extract a clean, human-friendly topic string from prompt text."""
    t = re.sub(r"```[\s\S]*?```", "", without_chips(text))
    t = re.sub(r"`[^`]*`", "", t)
    t = re.sub(r"[*_#~>]", "", t)
    t = re.sub(r"^[!\/@\-\*\d\.\s]+", "", t).strip()
    t = " ".join(t.split())
    if not t:
        return ""
    return t[0].upper() + t[1:]


_cache_lock = threading.Lock()
_summary_cache: dict[str, tuple[int, int, _Summary]] = {}


def _scan(path: Path, default_model: str | None) -> _Summary:
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return _Summary()
    ck = str(path)
    with _cache_lock:
        hit = _summary_cache.get(ck)
    if hit and (hit[0], hit[1]) == key:
        return hit[2]

    from axon.session.crypto import read_lines
    s = _Summary()
    for line in read_lines(path):
        if line.startswith('{"type": "tool_results"') and line.endswith("}"):     # most of the bytes, and only counted here
            s.count += 1
            s.last_type = "tool_results"
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        t = entry.get("type")
        data = entry.get("data", {})
        if not isinstance(data, dict):
            data = {}
        if t == "session_meta":
            s.workspace = data.get("workspace") or s.workspace
            continue
        if t == "session_rename":
            title = str(data.get("title") or "").strip()
            if title:
                s.custom_title, s.named = title, not data.get("auto")
            continue
        if t == "session_tag":
            tg = str(data.get("tag", "") or "").strip().lstrip("#")
            s.tags = [] if not tg or tg == "-" else [tg]
            continue
        if t == "session_star":
            s.starred = bool(data.get("starred", False))
            continue
        if t == "session_archive":
            s.archived = bool(data.get("archived", False))
            continue
        if t == "compaction" and isinstance(data.get("usage"), dict):  # /compact summary call
            usage = _usage_from(data["usage"])
            s.tokens += usage.input + usage.output
            s.cost += estimate_cost(data.get("model") or default_model, usage)
            continue
        if t not in _CONTENT_TYPES:
            continue
        s.count += 1
        s.last_type = t
        if t == "user_message":
            txt = data.get("content", "")
            texts: list[str] = []
            if isinstance(txt, str) and txt.strip():
                texts = [txt.strip()]
            elif isinstance(txt, list):
                texts = [str(b["text"]).strip() for b in txt if isinstance(b, dict) and b.get("text")]
            for tx in filter(None, map(without_notices, texts)):
                if not s.first_prompt:
                    s.first_prompt = (without_chips(tx) or tx).splitlines()[0].strip()[:48]
                if len(s.user_prompts) < 8:
                    s.user_prompts.append(tx)
                s.last_msg = tx.splitlines()[-1].strip()[:65]
        elif t == "assistant_turn":
            txt = data.get("text", "")
            if isinstance(txt, str) and txt.strip():
                if not s.first_assistant:
                    s.first_assistant = txt.strip()
                s.last_msg = txt.strip().splitlines()[0].strip()[:65]
            s.last_stop = str(data.get("stop_reason") or "")
            model = data.get("model") or default_model
            if model:
                s.model = str(model)
            u = data.get("usage")
            if isinstance(u, dict):
                usage = _usage_from(u)
                s.tokens += usage.input + usage.output
                s.cost += estimate_cost(model, usage)

    with _cache_lock:
        _summary_cache[ck] = (key[0], key[1], s)
    return s


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


class SessionStore:
    # The writer lease of the active session (see axon.session.lease). Defaults for a store that has not taken one yet.
    lease_owner = "terminal"                         # how other processes name this one: "open in the terminal"
    conflict: dict[str, Any] | None = None           # the other live process that holds the active session
    _lease: Any = None
    _lease_file: Path | None = None                  # the transcript `_lease` was last taken for
    _seen_size: int | None = None                    # its size when this store last read or wrote it
    _overridden: dict[str, Any] | None = None        # a holder the user chose to ignore, where its lease cannot be replaced

    def __init__(self, workspace: Path, session_dir: Path | None = None) -> None:
        self.workspace = Path(workspace)
        self.session_dir = Path(session_dir) if session_dir is not None else default_session_dir(self.workspace)
        storage.make_dirs(self.session_dir)
        self._explicit_dir = session_dir is not None
        self.legacy_dirs: list[Path] = [] if session_dir is not None else [
            d for d in legacy_session_dirs(self.workspace) if d != self.session_dir and d.is_dir()
        ]
        self.model: str | None = None  # active model, recorded with each assistant turn
        self.active_session_id: str = self._generate_session_id()
        self.active_file: Path = self.session_dir / "session.jsonl"
        self._activate(self.active_session_id, register=not storage.active_session_id())

    def _dirs(self) -> list[Path]:
        return [self.session_dir] + self.legacy_dirs

    def _file(self, session_id: str) -> Path:
        """Existing transcript for ``session_id`` (session folder first, then the flat layouts of
        the project and legacy dirs), else the path a new transcript will be written to."""
        new = storage.transcript_path(self.session_dir, session_id)
        if new.exists():
            return new
        name = f"{session_id}.jsonl"
        for d in self._dirs():
            p = d / name
            if p.exists():
                return p
        return new

    def _activate(self, session_id: str, register: bool = True) -> None:
        """Make ``session_id`` the session that session-less artifacts (pasted images) attach to and
        move its files out of the flat layout, if it still has any. A subagent's store (explicit
        dir) never redirects the main session's artifacts."""
        if register and not self._explicit_dir:
            storage.set_active_session(self.workspace, session_id)
        try:
            from axon.session import relayout
            pdir = None if self._explicit_dir else storage.project_dir(self.workspace, create=False)
            relayout.migrate_session(self.session_dir, session_id, pdir)
        except Exception:
            pass
        self.active_file = self._file(session_id)

    def exists(self, session_id: str) -> bool:
        return self._file(session_id).exists()

    # ── identity ──
    def _generate_session_id(self) -> str:
        """session_<date>_<workspace>_<unique>"""
        from datetime import datetime
        import uuid
        date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        ws_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.workspace.name).strip("_")[:60] or "workspace"
        # "_sub_" marks a subagent id (<parent>_sub_<n>) wherever ids are split, so a folder called "pub sub demo"
        # must not put it into a main session id
        return f"session_{date_str}_{ws_name}_{uuid.uuid4().hex[:6]}".replace("_sub_", "_sub-")

    def path_for(self, session_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", session_id or "") or session_id in (".", ".."):
            raise ValueError(f"Invalid session id: {session_id!r}")
        return storage.transcript_path(self.session_dir, session_id)

    def open(self, session_id: str | None = None) -> str:
        if session_id:
            self.active_session_id = session_id
        else:
            self.active_session_id = self._generate_session_id()
        self._activate(self.active_session_id)
        self._take_lease()
        return self.active_session_id

    def _take_lease(self) -> None:
        """Take the active session, or note who else is writing it (``conflict``): the caller decides what to do
        about it, and until then appends are refused.
        A subagent's store (explicit dir) writes its own transcript under its parent's lease."""
        if self._explicit_dir:
            return
        from axon.session import lease
        previous, folder = self._lease, lease.folder_for(self.active_file)
        self._lease = lease.acquire(folder, self.lease_owner)
        if previous is not None:
            previous.release()
        self._lease_file, self._seen_size, self._overridden = self.active_file, _size(self.active_file), None
        self.conflict = lease.holder(folder) if self._lease is None else None

    def _ensure_lease(self) -> None:
        """A session that was never ``open``ed (the one a fresh process starts with) takes its lease when it first writes,
        so a second terminal or page that resumes it is told it is in use instead of interleaving two histories."""
        if not self._explicit_dir and self._lease_file != self.active_file:
            self._take_lease()

    def held_by(self, session_id: str) -> dict[str, Any] | None:
        """The other live process writing ``session_id`` (pid, host, owner), or None when this process may open it."""
        from axon.session import lease
        info = lease.holder(lease.folder_for(self._file(session_id)))
        return info if info is not None and not lease.is_mine(info) else None

    def take_over(self) -> dict[str, Any] | None:
        """Continue here although another live process holds the active session: only for an explicit choice of the
        user. That process is refused at its next write. Returns who held it. Load the session again afterwards: the
        other process may have added to it since it was read."""
        if self._explicit_dir:
            return None
        from axon.session import lease
        folder = lease.folder_for(self.active_file)
        before = self.held_by(self.active_session_id)
        previous, self._lease = self._lease, lease.acquire(folder, self.lease_owner, force=True)
        if previous is not None:
            previous.release()
        self._lease_file, self.conflict = self.active_file, None
        self._overridden = self.held_by(self.active_session_id)        # still there: the folder is read-only
        return before

    def changed(self) -> bool:
        """Has something else written to the active transcript since this store last read or wrote it?"""
        return self._lease_file == self.active_file and _size(self.active_file) != self._seen_size

    def release(self) -> None:
        """The session ended here: another process may open it. A later append takes it again if it is still free."""
        from axon.session import lease
        held, self._lease = self._lease, None
        if held is None:
            return
        info = lease.holder(held.path.parent)
        if not held.stored or (info is not None and lease.is_mine(info)):      # else somebody took it over and may have written
            self._seen_size = _size(self.active_file)
        held.release()

    def _refuse_if_held(self, folder: Path, session_id: str) -> bool:
        """Raise SessionBusyError when another live process holds the session. Otherwise: is there a live lease?"""
        from axon.session import lease
        info = lease.holder(folder)
        if info is not None and not lease.is_mine(info) and info != self._overridden:
            if session_id == self.active_session_id:
                self.conflict = info
            raise lease.SessionBusyError(session_id, info)
        return info is not None

    @contextlib.contextmanager
    def _writing(self, target: Path) -> Iterator[None]:
        """Around one append to the conversation: raises SessionBusyError unless this process may write it. The lease
        file stays locked meanwhile, so nobody can take the session over between the check and the write."""
        from axon.session import lease
        folder = lease.folder_for(target)
        if self._explicit_dir or target != self.active_file:
            self._refuse_if_held(folder, session_id_of(target))
            yield
            return
        self._ensure_lease()
        if self._lease is None or not self._lease.stored:
            self._refuse_if_held(folder, self.active_session_id)
        if self._lease is not None and not self._lease.stored:
            yield                                    # a read-only folder holds no lease, and never blocks a session
            self._seen_size = _size(target)
            return
        with lease._exclusive(folder):
            if not self._refuse_if_held(folder, self.active_session_id) or self._lease is None:
                self._claim_again(folder, target)
            yield
            self._seen_size = _size(target)

    def _claim_again(self, folder: Path, target: Path) -> None:
        """The session is free and this store has no lease on it: it was released, taken over and left again, or its
        holder ended. Take it, unless somebody else wrote in between."""
        from axon.session import lease
        size = _size(target)
        if lease.holder(folder) is None and size is not None and size != self._seen_size:
            raise lease.SessionBusyError(self.active_session_id)
        taken = lease.acquire_locked(folder, self.lease_owner)
        if taken is None:                            # only where the system has no file locks: somebody was faster
            raise lease.SessionBusyError(self.active_session_id, lease.holder(folder))
        previous, self._lease = self._lease, taken
        if previous is not None:
            previous.release()
        self.conflict = None

    # ── writing ──
    def _write_record(self, target: Path, record_type: str, data: Any) -> None:
        with _say_why(target):
            self._save(target, record_type, data)

    def _save(self, target: Path, record_type: str, data: Any) -> None:
        storage.make_dirs(target.parent)
        if record_type in _LABEL_TYPES:
            if target == self.active_file:
                self._ensure_lease()
            before = target.stat() if target.exists() else None
            self._put(target, record_type, data)
            if before is not None:           # a star or a new name does not make an old chat the latest one (--continue, lists)
                with contextlib.suppress(OSError):
                    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            return
        with self._writing(target):
            self._put(target, record_type, data)

    def _put(self, target: Path, record_type: str, data: Any) -> None:
        if not target.exists() or target.stat().st_size == 0:
            meta = {"type": "session_meta", "timestamp": time.time(),
                    "data": {"workspace": str(self.workspace), "version": 1}}
            _append_line(target, _encode_line(target, meta))
        entry = {
            "type": record_type,
            "timestamp": time.time(),
            "data": data if isinstance(data, (dict, list, str, int, float, bool)) or data is None else str(data),
        }
        _append_line(target, _encode_line(target, entry))

    def append(self, record_type: str, data: Any) -> None:
        """Append one JSON line + fsync for crash durability (ADR-007). Raises SessionBusyError, and writes nothing,
        while another live process holds the session (see :meth:`take_over`)."""
        self._write_record(self.active_file, record_type, data)

    def append_user(self, text: str, skills: list[dict[str, str]] | None = None) -> None:
        self.append("user_message", {"role": "user", "content": text, **({"axon_skills": skills} if skills else {})})

    def append_turn(self, turn: AssistantTurn, model: str | None = None, cost: float | None = None,
                    duration_s: float | None = None, call: dict[str, Any] | None = None,
                    thinking_s: list[float] | None = None) -> None:
        """Persist an assistant turn: text, thinking, full tool inputs, usage, cost and timing."""
        u = turn.usage
        model = model or getattr(turn, "model", None) or self.model
        if cost is None and u is not None and model:
            cost = estimate_cost(model, u)
        turn_data = {
            "stop_reason": turn.stop_reason,
            "text": turn.text,
            "thinking": turn.thinking,
            "tool_uses": [{"id": tu.id, "name": tu.name, "input": tu.input,
                           **({"parse_error": tu.parse_error} if getattr(tu, "parse_error", None) else {})}
                          for tu in turn.tool_uses],
            "native": turn.native,
            "model": model,
            "cost": round(float(cost), 8) if cost is not None else None,
            "duration_s": round(float(duration_s), 3) if duration_s is not None else None,
            "usage": {
                "input": u.input, "output": u.output, "cache_read": u.cache_read,
                "cache_write": u.cache_write, "reasoning": u.reasoning,
                # the 1-hour share of cache_write is billed at a higher rate; without it a rebuilt ledger underprices
                **({"cache_write_1h": u.cache_write_1h} if getattr(u, "cache_write_1h", 0) else {}),
            } if u else None,
        }
        # What the timeline showed for this call (context size, provider, results fed back) and how long each
        # thinking block took, so a restored session draws the same rows as the live one.
        if call:
            turn_data["call"] = call
        if thinking_s:
            turn_data["thinking_s"] = thinking_s
        self.append("assistant_turn", turn_data)

    def append_results(self, results: list[ToolResultBlock], timings: dict[str, float] | None = None,
                       full_outputs: dict[str, str] | None = None) -> None:
        """Persist tool results (the content the model saw); ``timings`` maps tool_use_id -> seconds and
        ``full_outputs`` maps tool_use_id -> file holding the untruncated output."""
        self.append("tool_results", [
            {"tool_use_id": r.tool_use_id, "content": r.content, "is_error": r.is_error,
             **({"images": [i.to_dict() for i in r.images]} if getattr(r, "images", ()) else {}),
             **({"duration_s": round(timings[r.tool_use_id], 3)} if timings and r.tool_use_id in timings else {}),
             **({"full_output": full_outputs[r.tool_use_id]} if full_outputs and r.tool_use_id in full_outputs else {})}
            for r in results
        ])

    def append_early_result(self, r: ToolResultBlock) -> None:
        """One finished result of a batch that still runs (see read_conversation)."""
        self.append("tool_result_early", {"tool_use_id": r.tool_use_id, "content": r.content, "is_error": r.is_error})

    def append_permission(self, tool_use_id: str, tool: str, outcome: str, reason: str, source: str = "",
                          approval: str | None = None) -> None:
        """Persist a permission decision for a tool call (shown by /inspect and resumes)."""
        self.append("permission", {"tool_use_id": tool_use_id, "tool": tool, "outcome": outcome,
                                   "reason": reason, "source": source, "approval": approval})

    def append_rewind(self, messages: list[dict[str, Any]], mode: str, prompt_index: int) -> None:
        """Persist a conversation rewind: on resume the history is replaced by ``messages``. The
        transcript is append-only, so the rewound messages stay in the file (``/history all``)."""
        self.append("rewind", {"messages": messages, "mode": mode, "prompt_index": prompt_index})
        _journal("rewind", {"mode": mode, "prompt_index": prompt_index, "kept_messages": len(messages),
                            "transcript": str(self.active_file)}, self)

    def user_message_times(self, session_id: str | None = None) -> list[float]:
        """Timestamps of the user prompts in the *current* history of a transcript (oldest first).

        Rewinds keep a prefix of the prompts and compactions keep a suffix, mirroring read_conversation."""
        target = self._file(session_id or self.active_session_id)
        out: list[float] = []
        for entry in iter_records(target):
            t = entry.get("type")
            data = entry.get("data")
            if t == "turn_failed" and isinstance(data, dict) and data.get("rolled_back") and out:
                out.pop()  # that prompt is not in the replayed history
            elif t == "user_message":
                if isinstance(data, dict) and not is_user_prompt({"role": "user", **data}):
                    continue  # a tool-result carrier (e.g. a branched transcript), not a prompt
                try:
                    out.append(float(entry.get("timestamp") or 0.0))
                except (TypeError, ValueError):
                    out.append(0.0)
            elif t in ("rewind", "compaction") and isinstance(data, dict) and isinstance(data.get("messages"), list):
                n = sum(1 for m in data["messages"] if isinstance(m, dict) and is_user_prompt(m))
                if t == "rewind":
                    out = out[:n]
                else:
                    out = ([0.0] * max(0, n - len(out))) + (out[-n:] if n else [])
        return out

    def _meta_record(self, record_type: str, data: dict[str, Any], session_id: str | None) -> None:
        sid = session_id or self.active_session_id
        self._write_record(self._file(sid), record_type, data)

    def rename_session(self, new_title: str, session_id: str | None = None, auto: bool = False, path: Path | None = None) -> str:
        """Save the session's name. ``auto`` marks a name Axon wrote, which later turns may rewrite. ``path``: the
        transcript (:attr:`SessionMeta.path`) of a chat that may belong to another project."""
        clean_title = " ".join(new_title.split())[:64]
        data = {"title": clean_title, **({"auto": True} if auto else {})}
        if path is not None:
            self._write_record(path, "session_rename", data)
        else:
            self._meta_record("session_rename", data, session_id)
        _journal("rename", {"title": clean_title, "session": session_id or self.active_session_id}, self)
        self._list_chats()
        return clean_title

    def tag_session(self, tag_name: str, session_id: str | None = None) -> str:
        """Set (or clear with '-') the session tag."""
        clean_tag = tag_name.strip().lstrip("#")[:32]
        if clean_tag == "-":
            clean_tag = ""
        self._meta_record("session_tag", {"tag": clean_tag}, session_id)
        return clean_tag

    def _list_chats(self) -> None:
        """The guides in ~/.axon list the chats by name: a rename, delete or restore changes them."""
        if not self._explicit_dir:
            from axon.session.layout import refresh_guides
            refresh_guides(self.workspace)

    def is_starred(self, session_id: str | None = None) -> bool:
        sid = session_id or self.active_session_id
        target = self._file(sid)
        return _scan(target, self.model).starred if target.exists() else False

    def star_session(self, session_id: str | None = None) -> bool:
        """Toggle star/favorite status of a session."""
        new_status = not self.is_starred(session_id)
        self._meta_record("session_star", {"starred": new_status}, session_id)
        return new_status

    def is_archived(self, session_id: str | None = None) -> bool:
        target = self._file(session_id or self.active_session_id)
        return _scan(target, self.model).archived if target.exists() else False

    def archive_session(self, session_id: str | None = None, archived: bool = True) -> bool:
        """Put a chat away, or take it back out (``archived=False``). It stays where it is and can be resumed; only lists
        asked to ``hide_archived`` leave it out. False when there is no such chat."""
        if not self._file(session_id or self.active_session_id).exists():
            return False
        if self.is_archived(session_id) != archived:
            self._meta_record("session_archive", {"archived": archived}, session_id)
        return True

    def star_all_sessions(self, starred: bool | None = None) -> bool:
        """Toggle or set star status across all listed sessions."""
        recent = self.list_recent()
        if not recent:
            return False
        target_status = any(not m.is_starred for m in recent) if starred is None else starred
        for m in recent:
            if m.path.exists():
                self._meta_record("session_star", {"starred": target_status}, m.session_id)
        return target_status

    # ── reading ──
    def read_conversation(self, session_id: str, whole: bool = False) -> Conversation:
        """Reconstruct a Conversation without changing the active session. ``whole``: with the messages that a compaction
        replaced by its summary, for reading and exporting; the model must get the short form."""
        target = self._file(session_id)
        if not target.exists():
            raise FileNotFoundError(f"Session transcript not found: {target}")
        from axon.session.crypto import require_passphrase
        require_passphrase(target)                 # a wrong passphrase must not read as an empty chat
        messages: list[dict[str, Any]] = []
        prompt_start = 0          # len(messages) before the latest user_message record
        prev_type = ""
        checkpoint: Any = None    # what the last compaction kept besides its messages (absent in older sessions)
        early: dict[str, dict[str, Any]] = {}     # results saved before their batch ended; needed only when it never did
        damaged: list[str] = []
        summarized: list[dict[str, Any]] = []     # what compactions took out, oldest first
        for entry in iter_records(target, damaged=damaged):
            t = entry.get("type")
            data = entry.get("data", {})
            try:
                if t == "tool_result_early" and isinstance(data, dict):
                    early[str(data["tool_use_id"])] = data
                    continue
                if early and t in ("tool_results", "user_message", "assistant_turn", "compaction", "rewind"):
                    if t in ("user_message", "assistant_turn"):       # the batch was cut by a crash
                        answer_open_calls(messages, early)
                    early = {}
                if t == "turn_failed" and isinstance(data, dict):
                    # The failed prompt is kept in the file (and the journal) but never replayed to the model.
                    if data.get("rolled_back"):
                        messages = messages[:prompt_start]
                    prev_type = t
                    continue
                if t == "assistant_turn" and _is_legacy_error_turn(data):
                    if prev_type == "user_message":
                        messages = messages[:prompt_start]
                    prev_type = "turn_failed"
                    continue
                if t in _CONTENT_TYPES:
                    prev_type = t
                if t == "user_message" and isinstance(data, dict):
                    prompt_start = len(messages)
                    messages.append({"role": data.get("role", "user"), "content": data.get("content", ""),
                                     **({"axon_skills": data["axon_skills"]} if data.get("axon_skills") else {})})
                elif t == "assistant_turn" and isinstance(data, dict):
                    native = data.get("native")
                    if isinstance(native, dict) and native.get("role"):
                        msg = dict(native)
                        if msg.get("content") is None:
                            msg["content"] = ""
                        messages.append(msg)
                    elif isinstance(native, list):
                        messages.append({"role": "assistant", "content": native})
                    else:
                        blocks: list[dict[str, Any]] = []
                        if data.get("text"):
                            blocks.append({"type": "text", "text": data["text"]})
                        for tu in data.get("tool_uses", []) or []:
                            blocks.append({"type": "tool_use", "id": tu["id"], "name": tu["name"], "input": tu.get("input", {})})
                        if not blocks and isinstance(native, str) and native:
                            blocks.append({"type": "text", "text": native})
                        messages.append({"role": "assistant", "content": blocks or data.get("text", "")})
                elif t in ("compaction", "rewind") and isinstance(data, dict) and isinstance(data.get("messages"), list):
                    before, messages = messages, [dict(m) for m in data["messages"] if isinstance(m, dict)]
                    if t == "compaction":
                        if whole:
                            kept = 0
                            while kept < min(len(before), len(messages)) and before[-1 - kept].get("content") == messages[-1 - kept].get("content"):
                                kept += 1
                            summarized += before[:len(before) - kept]
                        checkpoint = data.get("checkpoint")
                    else:      # a rewind to before a compaction brings those messages back: not twice
                        first = messages[0].get("content") if messages else None
                        cut = next((i for i, m in enumerate(summarized) if m.get("content") == first), None) if messages else 0
                        if cut is not None:
                            del summarized[cut:]
                    # A compaction at a turn's first model call keeps that turn's prompt as the last message: a
                    # rolled-back failure that follows must cut there, not at the length before the compaction.
                    prompt_start = next((i for i in range(len(messages) - 1, -1, -1) if is_user_prompt(messages[i])),
                                        len(messages))
                elif t == "tool_results" and isinstance(data, list):
                    if data and isinstance(data[0], dict) and data[0].get("role") == "tool":
                        messages.extend(dict(m) for m in data if isinstance(m, dict))
                        continue
                    content = [
                        {
                            "type": "tool_result",
                            "tool_use_id": r["tool_use_id"],
                            "content": r.get("content", ""),
                            **({"is_error": True} if r.get("is_error") else {}),
                            **({"images": r["images"]} if r.get("images") else {}),
                        }
                        for r in data if isinstance(r, dict) and "tool_use_id" in r
                    ]
                    if content:
                        messages.append({"role": "user", "content": content})
            except (KeyError, TypeError):
                continue
        if early:
            answer_open_calls(messages, early)
        if damaged:
            from axon import notices
            messages = _drop_unasked_results(messages)
            notices.post(f"{len(damaged)} damaged line{'s' if len(damaged) != 1 else ''} in this chat could not be read (Axon or the "
                         "computer stopped while saving). The rest of the chat is here.")
        conv = Conversation([*summarized, *messages] if summarized else messages)
        conv.checkpoint = checkpoint if isinstance(checkpoint, dict) else None  # type: ignore[attr-defined]
        return conv

    def recorded_tool_outputs(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """Tool results recorded in a transcript, oldest first, numbered from 1:
        {"n", "id", "name", "target", "content", "full_output"}. ``content`` is the complete output
        (read from the saved sidecar when the model only saw a truncated copy)."""
        calls: dict[str, tuple[str, str]] = {}
        out: list[dict[str, Any]] = []
        for entry in iter_records(self._file(session_id or self.active_session_id)):
            t = entry.get("type")
            data = entry.get("data")
            if t == "assistant_turn" and isinstance(data, dict):
                for tu in data.get("tool_uses") or []:
                    if isinstance(tu, dict) and tu.get("id"):
                        inp = tu.get("input") if isinstance(tu.get("input"), dict) else {}
                        target = (inp.get("path") or inp.get("file_path") or inp.get("command") or inp.get("pattern")
                                  or inp.get("query") or inp.get("url") or inp.get("description") or "")
                        calls[str(tu["id"])] = (str(tu.get("name") or "?"), str(target))
            elif t == "tool_results" and isinstance(data, list):
                for r in data:
                    if not isinstance(r, dict):
                        continue
                    tid = str(r.get("tool_use_id") or r.get("tool_call_id") or "")
                    content = r.get("content", "")
                    if not isinstance(content, str):
                        content = json.dumps(content, ensure_ascii=False, default=str)
                    full = str(r.get("full_output") or "")
                    if full:
                        try:
                            content = Path(full).read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            pass
                    name, target = calls.get(tid, ("?", ""))
                    out.append({"n": len(out) + 1, "id": tid, "name": name, "target": target,
                                "content": content, "full_output": full})
        return out

    def last_failed_turn(self, session_id: str | None = None) -> dict[str, Any] | None:
        """{"prompt", "resume"} when the transcript ends on a failed model call (so /retry works after
        a resume), else None."""
        failed: dict[str, Any] | None = None
        last_prompt = ""
        prev = ""
        for entry in iter_records(self._file(session_id or self.active_session_id)):
            t = entry.get("type")
            data = entry.get("data")
            if t == "turn_failed" and isinstance(data, dict):
                failed = {"prompt": str(data.get("prompt") or ""), "resume": bool(data.get("resume"))}
            elif t == "assistant_turn" and _is_legacy_error_turn(data):
                failed = {"prompt": last_prompt if prev == "user_message" else "", "resume": prev != "user_message"}
            elif t == "rewind":
                failed = None     # the user went back past the failed prompt: nothing left to retry
            elif t in _CONTENT_TYPES:
                failed = None
                if t == "user_message" and isinstance(data, dict):
                    c = data.get("content")
                    last_prompt = c if isinstance(c, str) else " ".join(
                        str(b.get("text", "")) for b in (c or []) if isinstance(b, dict) and b.get("type") == "text")
            if t in _CONTENT_TYPES or t == "turn_failed":
                prev = t if not (t == "assistant_turn" and _is_legacy_error_turn(data)) else "turn_failed"
        return failed

    def load(self, session_id: str) -> Conversation:
        """Reconstruct Conversation and make it the active session."""
        size = _size(self._file(session_id))
        conv = self.read_conversation(session_id)
        self.open(session_id)
        if self._seen_size is not None and self._seen_size != size:
            conv = self.read_conversation(session_id)      # another process added to it before it was ours
        return conv

    def _subagent_files(self, session_id: str) -> list[Path]:
        """Subagent transcripts of a session, by index: ``<id>/subagents/<n>.jsonl`` (flat
        ``<id>_sub_<n>.jsonl`` files of the older layout are found too)."""
        found: dict[int, Path] = {}
        for d in reversed(self._dirs()):
            for p in d.glob(f"{glob_escape(session_id)}_sub_*.jsonl"):
                if not p.name.endswith(".traces.jsonl"):  # legacy per-subagent trace files are not transcripts
                    found[_sub_index_of(p)] = p
        for p in (self.session_dir / storage._sid_dirname(session_id) / "subagents").glob("*.jsonl"):
            if p.stem.isdigit():  # <n>.jsonl; <n>.trace.jsonl / <n>.todos.json are not transcripts
                found[int(p.stem)] = p
        return [found[k] for k in sorted(found)]

    def load_ledger(self, session_id: str, model: str, include_subagents: bool = True) -> Ledger:
        """Rebuild the Ledger of a session from recorded usage (plus its subagents)."""
        ledger = Ledger()
        self._fill_ledger(ledger, self._file(session_id), model, "main")
        if include_subagents and storage.split_subagent_id(session_id)[1] is None:
            for sub_file in self._subagent_files(session_id):
                self._fill_ledger(ledger, sub_file, model, f"subagent_{_sub_index_of(sub_file)}")
        return ledger

    def _fill_ledger(self, ledger: Ledger, path: Path, model: str, source: str) -> None:
        if not path.exists():
            return
        for entry in iter_records(path):
            t = entry.get("type")
            if t not in ("assistant_turn", "compaction"):
                continue
            data = entry.get("data", {})
            u = data.get("usage") if isinstance(data, dict) else None
            if isinstance(u, dict):  # a /compact record carries the summary call's usage
                _ledger_record(ledger, str(data.get("model") or model), _usage_from(u),
                               "compaction" if t == "compaction" else source)

    def load_workspace_ledger(self, model: str) -> Ledger:
        """Cumulative ledger across this workspace's sessions (subagents included)."""
        total = Ledger()
        metas = self.list_recent()
        total.chat_count = len(metas)
        for m in metas:
            self._fill_ledger(total, m.path, model, "main")
            for sub in self._subagent_files(m.session_id):
                self._fill_ledger(total, sub, model, f"subagent_{_sub_index_of(sub)}")
        return total

    # ── listing ──
    def _main_files(self, all_workspaces: bool = False, strict: bool = False) -> list[tuple[Path, os.stat_result]]:
        """Main transcripts: every session folder of the project, plus flat transcripts of the
        older layout, plus legacy files that belong to this workspace (or carry no workspace
        record, unless ``strict``)."""
        out: list[tuple[Path, os.stat_result]] = []
        seen: set[str] = set()
        ws_key = _norm_ws(self.workspace)
        for idx, d in enumerate(self._dirs()):
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                if e.name.startswith(".") or (e.name.startswith("_") and e.is_dir()):
                    continue
                if e.is_dir():  # sessions/<id>/session.jsonl
                    sid, p = e.name, Path(e.path) / storage.SESSION_FILE
                elif e.name.endswith(".jsonl") and "_sub_" not in e.name and not e.name.endswith(".traces.jsonl"):
                    sid, p = e.name[:-6], Path(e.path)  # flat layout: sessions/<id>.jsonl
                else:
                    continue
                if sid in seen:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                # The per-project directory belongs to this project; shared/legacy
                # directories are filtered by the workspace recorded in session_meta.
                shared = idx > 0 or self._explicit_dir
                if not all_workspaces and shared:
                    ws = _scan(p, self.model).workspace
                    if ws and _norm_ws(ws) != ws_key:
                        continue
                    if not ws and strict and idx > 0:
                        continue
                seen.add(sid)
                out.append((p, st))
        out.sort(key=lambda x: x[1].st_mtime, reverse=True)
        return out

    def _sub_index(self) -> dict[str, list[Path]]:
        idx: dict[str, list[Path]] = {}
        try:
            for d in self._dirs():
                for e in os.scandir(d):
                    if e.is_dir():
                        for p in (Path(e.path) / "subagents").glob("*.jsonl"):
                            if p.stem.isdigit():
                                idx.setdefault(e.name, []).append(p)
                    elif e.name.endswith(".jsonl") and "_sub_" in e.name and not e.name.endswith(".traces.jsonl"):
                        parent = e.name[:-6].rsplit("_sub_", 1)[0]
                        idx.setdefault(parent, []).append(Path(e.path))
        except OSError:
            pass
        return idx

    def list_recent(self, limit: int | None = None, all_workspaces: bool = False, hide_archived: bool = False) -> list[SessionMeta]:
        """Sessions of this workspace (legacy unscoped transcripts included), newest first."""
        files = self._main_files(all_workspaces)
        if hide_archived:
            files = [f for f in files if not _scan(f[0], self.model).archived]
        if limit is not None:
            files = files[:limit]
        subs = self._sub_index()
        return [self._listed(f, st, subs.get(session_id_of(f), [])) for f, st in files]

    def _listed(self, f: Path, st: os.stat_result, subs: list[Path]) -> SessionMeta:
        s = _scan(f, self.model)
        tokens, cost = s.tokens, s.cost
        for sub in subs:
            ss = _scan(sub, self.model)
            tokens += ss.tokens
            cost += ss.cost
        title = s.custom_title or s.first_prompt
        if not title:
            from datetime import datetime
            title = f"New Session ({datetime.fromtimestamp(st.st_mtime).strftime('%I:%M %p')})"
        return SessionMeta(
            session_id=session_id_of(f), created_at=st.st_mtime, model=s.model, message_count=s.count,
            path=f, first_prompt=title, total_tokens=tokens, total_cost=round(cost, 5),
            is_starred=s.starred, tags=list(s.tags), archived=s.archived, workspace=s.workspace or "",
            prompts=list(s.user_prompts), first_answer=s.first_assistant, last_message=s.last_msg)

    def list_everywhere(self, limit: int = 100, hide_archived: bool = False) -> list[SessionMeta]:
        """The newest chats of all projects. Each says its ``workspace``: resuming one means starting Axon in that folder."""
        found: list[tuple[Path, os.stat_result]] = []
        for f in (storage.axon_home() / "projects").glob(f"*/sessions/[!_.]*/{storage.SESSION_FILE}"):
            with contextlib.suppress(OSError):
                found.append((f, f.stat()))
        found.sort(key=lambda x: x[1].st_mtime, reverse=True)
        out: list[SessionMeta] = []
        for f, st in found:
            if len(out) >= limit:
                break
            if not (hide_archived and _scan(f, self.model).archived):
                out.append(self._listed(f, st, [p for p in (f.parent / "subagents").glob("*.jsonl") if p.stem.isdigit()]))
        return out

    def dashboard_sessions(self, active_id: str, limit: int | None = None, hide_archived: bool = False) -> list[DashboardSession]:
        files = self._main_files()
        if hide_archived:
            files = [f for f in files if not _scan(f[0], self.model).archived]
        if limit is not None:
            files = files[:limit]
        subs = self._sub_index()
        out: list[DashboardSession] = []
        for f, st in files:
            s = _scan(f, self.model)
            tokens, cost = s.tokens, s.cost
            for sub in subs.get(session_id_of(f), []):
                ss = _scan(sub, self.model)
                tokens += ss.tokens
                cost += ss.cost
            title = ""
            if s.custom_title:
                title = s.custom_title[:28]
            elif s.user_prompts:
                for p in s.user_prompts:
                    pc = clean_session_topic(p)
                    if len(pc) > 3 and pc.lower() not in ("hi", "hello", "hey", "test"):
                        title = pc[:28]
                        break
                if not title:
                    title = clean_session_topic(s.user_prompts[0])[:28]
            elif s.first_assistant:
                title = clean_session_topic(s.first_assistant)[:28]
            if not title:
                from datetime import datetime
                title = f"New Session ({datetime.fromtimestamp(st.st_mtime).strftime('%I:%M %p').lstrip('0')})"
            is_curr = session_id_of(f) == active_id
            last_msg = s.last_msg or ("Active workspace session" if is_curr else "")
            if s.last_type == "assistant_turn" and s.last_stop in ("", "end_turn", "stop"):
                status = "completed"
            elif s.last_type in ("tool_results",) or s.last_stop == "tool_use":
                status = "working"
            else:
                status = "needs_input"
            out.append(DashboardSession(
                id=session_id_of(f), title=title, last_message=last_msg or "Ready for prompt", status=status,
                updated_at=st.st_mtime, is_current=is_curr, path=f, total_tokens=tokens,
                message_count=s.count, tags=list(s.tags), is_starred=s.starred, total_cost=round(cost, 5), archived=s.archived,
            ))
        return out

    # ── deletion (to the trash) ──
    def _session_artifacts(self, session_id: str) -> list[Path]:
        """Everything that belongs to a session: its folder (transcript, subagents, trace, screen
        log, outputs, checkpoints, todos, exports ...) plus any leftovers of the flat layouts."""
        try:
            from axon.session import relayout
            pdir = None if self._explicit_dir else storage.project_dir(self.workspace, create=False)
            relayout.migrate_session(self.session_dir, session_id, pdir)
        except Exception:
            pass
        main_file = self._file(session_id)
        folder = self.session_dir / storage._sid_dirname(session_id)
        sub_traces = [p for d in self._dirs() for p in d.glob(f"{glob_escape(session_id)}_sub_*.traces.jsonl")]
        items: list[Path] = [folder, main_file, *self._subagent_files(session_id), *sub_traces,
                             main_file.with_name(f"{session_id}.traces.jsonl"),
                             self.workspace / ".axon" / "checkpoints" / session_id]
        try:
            pdir = storage.project_dir(self.workspace, create=False)
            items += [pdir / "traces" / f"{session_id}.jsonl", pdir / "checkpoints" / session_id,
                      pdir / "todos" / f"{session_id}.json", pdir / "outputs" / session_id]
        except Exception:
            pass
        out: list[Path] = []
        for p in items:
            # a file inside the session folder travels with the folder
            if p.exists() and p not in out and not (p != folder and folder in p.parents):
                out.append(p)
        return out

    def trash_root(self) -> Path:
        try:
            from axon import storage
            return storage.trash_dir(self.workspace)
        except Exception:
            return self.session_dir.parent / "trash"

    def delete_session(self, session_id: str) -> bool:
        """Move a session (transcript, subagents, traces, checkpoints, todos, outputs) to the
        project trash. Nothing is destroyed; :meth:`restore_session` undoes it."""
        import shutil
        main_file = self._file(session_id)
        if not main_file.exists():
            return False
        title = ""
        try:
            title = _scan(main_file, self.model).custom_title or _scan(main_file, self.model).first_prompt
        except Exception:
            pass
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = self.trash_root() / f"{stamp}_{session_id}"
        n = 2
        while dest.exists():
            dest = self.trash_root() / f"{stamp}_{session_id}-{n}"
            n += 1
        moved: list[dict[str, str]] = []
        try:
            dest.mkdir(mode=0o700, parents=True, exist_ok=False)
        except OSError:
            return False
        self.last_trash = dest               # callers that need the folder name must not rescan every trashed session
        for i, src in enumerate(self._session_artifacts(session_id)):
            target = dest / f"{i:02d}_{src.name}"
            try:
                _retry(lambda s=src, t=target: shutil.move(str(s), str(t)))
                moved.append({"from": str(src), "to": target.name})
            except OSError:
                continue
        manifest = {"session_id": session_id, "title": title, "deleted_at": time.time(),
                    "workspace": str(self.workspace), "items": moved}
        try:
            atomic_write_text(dest / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        except OSError:
            pass
        with _cache_lock:
            _summary_cache.pop(str(main_file), None)
        deleted = not main_file.exists() and bool(moved)
        if deleted:
            from axon.runtime.api import forget_session
            forget_session(session_id)
        _journal("delete", {"session": session_id, "title": title, "trash": str(dest), "files": len(moved)}, self)
        self._list_chats()
        if session_id == self.active_session_id:
            self.open()
        return deleted

    def list_trash(self) -> list[dict[str, Any]]:
        """Trashed sessions of this project, newest first: {id, title, deleted_at, path, files}."""
        out: list[dict[str, Any]] = []
        root = self.trash_root()
        try:
            dirs = [d for d in root.iterdir() if d.is_dir()]
        except OSError:
            return out
        for d in dirs:
            try:
                meta = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {"session_id": d.name.split("_", 1)[-1], "deleted_at": d.stat().st_mtime, "items": []}
            out.append({"id": str(meta.get("session_id") or d.name), "title": str(meta.get("title") or ""),
                        "deleted_at": float(meta.get("deleted_at") or 0), "path": d,
                        "files": len(meta.get("items") or [])})
        out.sort(key=lambda m: m["deleted_at"], reverse=True)
        return out

    def _its_place(self, recorded: str) -> Path:
        """Where a trashed file goes back to: below this project's data folder, also when that was moved since."""
        path = Path(recorded)
        parts, project = path.parts, self.trash_root().parent
        for i in range(len(parts) - 2, 0, -1):
            if parts[i - 1] == "projects" and re.search(r"-[0-9a-f]{10}$", parts[i]):
                return project.joinpath(*parts[i + 1:])
        return path

    def restore_session(self, query: str) -> str | None:
        """Move a trashed session back (id, unique prefix or trash folder name). Returns its id.
        Files whose original location is occupied are left in the trash folder."""
        import shutil
        q = query.strip()
        exact = self.trash_root() / q if q and q == Path(q).name and q not in (".", "..") else None
        if exact is not None and exact.is_dir() and not exact.is_symlink():
            hit = [{"id": q.split("_", 1)[-1], "path": exact}]        # a folder name: do not read every manifest in the trash
            try:
                hit[0]["id"] = str(json.loads((exact / "manifest.json").read_text(encoding="utf-8")).get("session_id") or hit[0]["id"])
            except (OSError, ValueError, AttributeError):
                pass
        else:
            items = self.list_trash()
            hit = ([m for m in items if m["id"] == q or m["path"].name == q]
                   or [m for m in items if m["id"].startswith(q) or m["path"].name.startswith(q)])
        if not q or not hit:
            return None
        entry = hit[0]  # newest deletion of that session
        d: Path = entry["path"]
        try:
            meta = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        left = []
        for it in meta.get("items") or []:
            src, dst = d / str(it.get("to")), self._its_place(str(it.get("from")))
            if not src.exists():
                continue
            try:
                if dst.exists() and not (dst.is_dir() and src.is_dir()):
                    left.append(it)
                    continue
                storage.make_dirs(dst.parent)
                if dst.is_dir():  # the session folder was re-created meanwhile (a log was still being written)
                    from axon.session.relayout import _move
                    _move(src, dst, dst)
                    if src.exists():
                        left.append(it)
                else:
                    _retry(lambda s=src, t=dst: shutil.move(str(s), str(t)))
            except OSError:
                left.append(it)
        if meta.get("by") == "cleanup":             # put away for its age: as old as before, it would go again tomorrow
            with contextlib.suppress(OSError):
                os.utime(self._file(str(entry["id"])))
        if not left:
            shutil.rmtree(d, ignore_errors=True)
        else:
            meta["items"] = left
            try:
                atomic_write_text(d / "manifest.json", json.dumps(meta, indent=2, ensure_ascii=False))
            except OSError:
                pass
        _journal("restore", {"session": entry["id"], "from": str(d), "left_in_trash": len(left)}, self)
        self._list_chats()
        return str(entry["id"])

    def delete_all_sessions(self, keep_active: bool = False) -> int:
        """Move every session listed for this workspace (and their subagents) to the trash."""
        count = 0
        for m in self.list_recent():
            if keep_active and m.session_id == self.active_session_id:
                continue
            if self.delete_session(m.session_id):
                count += 1
        if not keep_active:
            self.open()
        return count

    def latest(self) -> str | None:
        """Most recent session of *this* workspace (unscoped legacy files are ignored)."""
        files = self._main_files(strict=True)
        return session_id_of(files[0][0]) if files else None


def restore_retry_state(agent: Any, session_id: str | None = None) -> None:
    """After a resume: if the session ended on a failed model call, make /retry able to resend it."""
    try:
        failed = agent.session.last_failed_turn(session_id)
    except Exception:
        failed = None
    try:
        agent.last_failed_turn = failed
    except Exception:
        pass
    try:                                    # the done-when goal (its round limit and last verdict) comes back too
        from axon.agent.goal import restore_goal
        restore_goal(agent, str(session_id or getattr(agent.session, "active_session_id", "") or ""))
    except Exception:
        pass


def _journal(kind: str, data: dict[str, Any], store: "SessionStore") -> None:
    try:
        from axon.session import activity
        activity.record(kind, data, workspace=store.workspace, session_id=store.active_session_id)
    except Exception:
        pass


LIBRARY_RECORD_TYPES = ("skill_run", "subagent_result", "hook_run", "command_run", "plan", "saved")


def library_record_text(t: str, d: dict[str, Any]) -> str:
    """One line for a library record (see axon.session.library)."""
    if t == "skill_run":
        return f"skill /{d.get('name', '')} {d.get('args', '')}".rstrip() + f" ({d.get('source') or 'user'})"
    if t == "subagent_result":
        return (f"subagent {d.get('agent_type', '')} #{d.get('index', '')} {d.get('status', '')}: "
                f"{d.get('title') or d.get('prompt', '')} -> {str(d.get('result') or '')[:200]}")
    if t == "hook_run":
        return f"hook {d.get('event', '')}" + (" BLOCKED" if d.get("blocked") else "") + f" {d.get('message') or ''}".rstrip()
    if t == "command_run":
        return f"/{d.get('name', '')} {d.get('args', '')}".rstrip() + f" ({d.get('kind', '')})"
    if t == "plan":
        return f"plan {d.get('action', '')} {d.get('path', '')}".rstrip()
    return f"{d.get('action', 'saved')} {d.get('type', '')}/{d.get('name', '')} -> {d.get('copy') or d.get('path', '')}"


def iter_history(path: Path) -> Iterator[dict[str, Any]]:
    """Every conversation record of a transcript in file order, including messages that a rewind
    or compaction later removed: {"index", "type", "timestamp", "role", "text", "data"}."""
    i = 0
    for entry in iter_records(path):
        t = entry.get("type")
        data = entry.get("data")
        if t not in _CONTENT_TYPES and t not in ("rewind", "compaction", "side_question", "shell_command",
                                                 "steer_message", "unsent_messages", *LIBRARY_RECORD_TYPES):
            continue
        i += 1
        text = ""
        role = ""
        if t == "user_message" and isinstance(data, dict):
            role = "user"
            c = data.get("content")
            text = c if isinstance(c, str) else " ".join(
                str(b.get("text", "")) for b in (c or []) if isinstance(b, dict) and b.get("type") == "text")
            heard, rest = split_notices(text)
            if heard:
                role, text = ("user", rest) if rest else ("event", "; ".join(heard))
        elif t == "assistant_turn" and isinstance(data, dict):
            role = "assistant"
            text = str(data.get("text") or "")
            if not text and isinstance(data.get("native"), dict):
                nc = data["native"].get("content")
                text = nc if isinstance(nc, str) else ""
            tools = [str(tu.get("name")) for tu in data.get("tool_uses") or [] if isinstance(tu, dict)]
            if tools:
                text = (text + " " if text else "") + f"[tools: {', '.join(tools)}]"
        elif t == "tool_results" and isinstance(data, list):
            role = "tool"
            text = " | ".join(str(r.get("content", ""))[:200] for r in data if isinstance(r, dict))
        elif t in ("rewind", "compaction") and isinstance(data, dict):
            role = "event"
            text = f"{t}: history replaced by {len(data.get('messages') or [])} message(s)"
        elif t == "side_question" and isinstance(data, dict):
            role = "event"
            text = f"/btw {data.get('question', '')} -> {data.get('answer', '')}"
        elif t == "shell_command" and isinstance(data, dict):
            role = "event"
            text = f"!{data.get('command', '')} (exit {data.get('exit_code')})"
        elif t == "steer_message" and isinstance(data, dict):
            role = "user"
            text = f"[steer] {data.get('text', '')}"
        elif t in LIBRARY_RECORD_TYPES and isinstance(data, dict):
            role = "event"
            text = library_record_text(t, data)
        elif t == "unsent_messages" and isinstance(data, dict):
            role = "event"
            text = f"unsent at exit: {len(data.get('queue') or [])} queued, draft {len(str(data.get('draft') or ''))} chars"
        yield {"index": i, "type": t, "timestamp": entry.get("timestamp"), "role": role, "text": text, "data": data}


def session_id_of(path: Path) -> str:
    """Session id of a transcript path: ``<id>/session.jsonl`` -> ``<id>``, flat ``<id>.jsonl`` -> ``<id>``."""
    path = Path(path)
    return path.parent.name if path.name == storage.SESSION_FILE else path.stem


def _sub_index_of(path: Path) -> int:
    """Subagent number of ``subagents/<n>.jsonl`` or the flat ``<id>_sub_<n>.jsonl``."""
    m = re.search(r"(\d+)$", Path(path).stem)
    return int(m.group(1)) if m else 0


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)


def load_dashboard_sessions(
    workspace: Path,
    active_id: str,
    limit: int | None = None,
    session_dir: Path | None = None,
) -> list[DashboardSession]:
    """Structured session list for the interactive switcher."""
    store = SessionStore(Path(workspace), session_dir=session_dir)
    return store.dashboard_sessions(active_id, limit=limit)


# Backward-compatible private alias used by the switcher
_clean_session_topic = clean_session_topic
