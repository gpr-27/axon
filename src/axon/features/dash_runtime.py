"""Live agent plumbing for the dashboard: event hub, chat runtimes (own agent or the REPL's agent), slash
command runner, shell jobs and attachments.

A *runtime* wraps one agent. Every event the agent emits goes through the same ``on_event`` stream the terminal
renderer uses (the original callback is kept and called first), is turned into a JSON dict and appended to an
:class:`EventHub` ring buffer that the page follows over SSE. The hub numbers events, so a page that lost its
connection resumes from the last number it saw without losing any output.
"""
from __future__ import annotations

import contextlib
import ctypes
import io
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterator

from axon.session.crypto import seal, unseal
from axon import storage
from axon.agent.state import StopSafeLock, from_client
from axon.features.dash_ansi import ansi_to_html, strip_ansi
from axon.features.dash_common import DashError
from axon.runtime import states as S
from axon.runtime.api import RuntimeCore
from axon.runtime.asking import allowed_now
from axon.runtime.recovery import RESTART
from axon.runtime.store import AlreadyAnswered, ArgumentsChanged, IllegalTransition, KeyReused, Store, StoreError

APPROVAL_TIMEOUT_S = 600
MAX_EVENT_TEXT = 100_000
APPROVAL_CHOICES = ("once", "always", "rule", "deny")
CHOICE_WORDS = {"once": "allowed once", "always": "allowed for this session", "rule": "always allowed", "deny": "denied",
                "accept": "accepted", "decline": "declined", "cancel": "cancelled", "skip": "skipped"}
BY_A_RULE = "rule"                    # who "answered" a request that a new rule covers


def _name(by: str) -> str:
    """A person's device may be called like one of the words that Axon itself answers with."""
    return f'"{by}"' if by in ("stop", "timeout", BY_A_RULE, RESTART) else by


THIS_COMPUTER = "this computer"


# ─── events ─────────────────────────────────────────────────────────────────

RING_BYTES = 16 * 1024 * 1024         # of events kept in memory per chat
READER_BYTES = 8 * 1024 * 1024        # how far one reader may fall behind before it is cut off
READ_BYTES = 1024 * 1024              # handed to a reader at a time
SHELL_RING_BYTES = 48 * 1024 * 1024   # a shell job stops at 8 MB of output; as HTML that is more


def _weight(value: Any) -> int:
    """About how much memory an event takes."""
    if isinstance(value, str):
        return sys.getsizeof(value)
    if isinstance(value, dict):
        return 64 + sum(64 + _weight(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return 64 + sum(8 + _weight(v) for v in value)
    return 32


class Reader:
    """One client that follows a hub. It is cut off, with ``on_drop``, when it falls too far behind; the events stay, and
    it can come back and go on. ``missed``: it does not get every event after the number it asked for."""

    def __init__(self, hub: "EventHub", since: int, on_drop: Callable[[], None]) -> None:
        self.hub, self.since, self.on_drop = hub, since, on_drop
        self.behind = 0                   # bytes it has not taken, with those it was handed last: they may still be on their way
        self.handed = 0
        self.missed = self.dropped = False

    def read(self, timeout: float = 15.0) -> tuple[list[tuple[int, dict[str, Any]]], bool]:
        """(the next events, some were missed). Asking again means that the last ones arrived."""
        hub, out = self.hub, []
        with hub.cond:
            self.behind, self.handed = max(0, self.behind - self.handed), 0
            if hub.seq <= self.since and not hub.closed:
                hub.cond.wait(timeout)
            gap = self.missed or self.since < hub.dropped
            self.missed = False
            self.behind, full, after = 0, False, self.since
            for (n, d), w in zip(hub.buf, hub.sizes):
                if n <= after:
                    continue
                self.behind += w
                full = full or bool(out) and self.handed + w > READ_BYTES
                if not full:
                    out.append((n, d))
                    self.handed += w
                    self.since = n
            return out, gap

    def close(self) -> None:
        with self.hub.cond:
            self.hub.readers.discard(self)


class EventHub:
    """Numbered ring buffer with blocking reads (one per runtime / shell job), limited in events and in bytes.

    ``epoch`` names this buffer: numbers only compare within one epoch, so a page that comes back after the server was
    restarted is told to read the record again. For a chat the numbers are also those of its record (see Runtime)."""

    def __init__(self, cap: int = 6000, max_bytes: int = RING_BYTES, reader_bytes: int = READER_BYTES) -> None:
        self.epoch = secrets.token_hex(6)
        self.seq = 0
        self.cap, self.max_bytes, self.reader_bytes = cap, max_bytes, reader_bytes
        self.dropped = 0                  # the highest number that is not in the buffer any more
        self.buf: deque[tuple[int, dict[str, Any]]] = deque()
        self.sizes: deque[int] = deque()  # of the events in buf; `bytes` is their sum
        self.bytes = 0
        self.readers: set[Reader] = set()
        self.last = time.monotonic()      # when something happened here
        self.order = StopSafeLock()       # an event gets its number and its place in the record in one step
        self.cond = threading.Condition()
        self.closed = False
        self.prepare: Callable[[], None] | None = None
        self.before_commit: Callable[[], None] | None = None
        self.sink: Callable[[str, dict[str, Any], int], None] | None = None

    def emit(self, kind: str, data: dict[str, Any] | None = None, commit: Callable[[int, dict[str, Any]], None] | None = None) -> int:
        """Send an event. *commit* stores it together with the change it tells about; when it raises, there is no event."""
        d = dict(data or {})
        d["type"] = kind
        d.setdefault("ts", time.time())
        weight = _weight(d)
        with self.order:
            self._prepare()
            n = self.seq + 1              # only who has `order` changes it
            if commit is not None:
                if self.before_commit is not None:       # who follows the stored events must not see this one before older text
                    self.before_commit()
                commit(n, d)
            slow: list[Reader] = []
            with self.cond:
                self.seq = n
                self.last = time.monotonic()
                self.buf.append((n, d))
                self.sizes.append(weight)
                self.bytes += weight
                while len(self.buf) > self.cap or (self.bytes > self.max_bytes and len(self.buf) > 1):
                    self.dropped = self.buf.popleft()[0]
                    self.bytes -= self.sizes.popleft()
                for r in self.readers:
                    r.behind += weight
                    if r.behind > self.reader_bytes and r.behind > weight:       # one big event alone is not falling behind
                        r.dropped = True
                        slow.append(r)
                self.readers.difference_update(slow)
                self.cond.notify_all()
            for r in slow:
                r.on_drop()
            if self.sink is not None:
                try:
                    self.sink(kind, d, n)
                except Exception:
                    pass                  # the record is a convenience: a full disk must not stop the turn
        return n

    def follow(self, since: int, on_drop: Callable[[], None] = lambda: None) -> Reader:
        """Read from number *since* on. A reader that would start too far behind starts later, and is told it missed some."""
        r = Reader(self, since, on_drop)
        with self.cond:
            for (n, _), w in zip(reversed(self.buf), reversed(self.sizes)):
                if n <= since:
                    break
                if r.behind + w > self.reader_bytes // 2 and r.behind:
                    r.since, r.missed = n, True
                    break
                r.behind += w
            self.readers.add(r)
        return r

    def _prepare(self) -> None:
        if self.prepare is not None:
            try:
                self.prepare()
            except Exception:
                pass                      # no record can be opened: events are numbered without it

    def take(self) -> int:
        """A number for an event that goes to the record only."""
        with self.cond:
            self.seq += 1
            return self.seq

    def start_at(self, seq: int) -> None:
        """Go on from a record that already holds *seq* events; those are not in the buffer."""
        with self.cond:
            if seq > self.seq:
                self.seq = self.dropped = seq

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def read(self, since: int, timeout: float = 15.0) -> tuple[list[tuple[int, dict[str, Any]]], bool]:
        """(events after *since*, gap). ``gap`` means some events after *since* are not in the buffer any more."""
        with self.cond:
            if self.seq <= since and not self.closed:
                self.cond.wait(timeout)
            return [(n, d) for n, d in self.buf if n > since], since < self.dropped


# A label that a secret may follow. Text is not cut where a secret could be on its way: its two halves would each look harmless.
_LABEL = re.compile(r"(?i)key|token|secret|pass|pwd|auth|bearer|cookie|credential|private|dsn|salt|signing|connection_string|database_url")
_ENDS_IN_LABEL = re.compile(rf"(?i)(?:{_LABEL.pattern[4:]})[\w\-]*[\"'`*]*\s*[=:]?\s*[\"'`]?$")
_ENV_LIKE = re.compile(r"^\s*(?:export\s+)?[A-Z][A-Z0-9_]*\s*=")
HELD_MOST = 64_000


def safe_cut(text: str, ends: list[int], clean: Callable[[str], str]) -> int:
    """How much of a text that still grows can be redacted and stored now: one of *ends* (where its fragments end), or 0.
    The rest waits for more, because it may hold the start of a secret, of a private key or of a block of NAME=value lines."""
    if len(text) > HELD_MOST:                       # nothing is held back without end
        return max((e for e in ends if e <= len(text) - 4000), default=0)
    whole, tried = clean(text), 0
    for cut in reversed(ends):
        if not (text[cut - 1:cut].isspace() or text[cut:cut + 1].isspace()):
            continue                                # inside a word
        tried += 1
        if tried > 12:
            break
        head = text[:cut]
        line = head.rstrip("\n").rsplit("\n", 1)[-1]
        if _ENV_LIKE.match(line) or _ENDS_IN_LABEL.search(line) or (not head.endswith("\n") and _LABEL.search(line)):
            continue
        if clean(head) + clean(text[cut:]) == whole and clean(head + "x") == clean(head) + "x":     # nothing reaches over the cut
            return cut
    return 0


class EventLog:
    """One ordered, replayable record per session: ``web-events.jsonl`` beside the transcript.

    Each line is {seq, ts, type, parent, data}. ``parent`` names the step an event belongs to (``call:<n>`` for
    a model call, the tool id for a tool result). Large bodies are written once under ``web-events-blobs/`` and
    the event keeps a reference ({"$blob", "len", "head"}), so nothing is duplicated and nothing is lost.
    Everything passes the secret redactor before it reaches the disk. Text that still streams is stored only up to where
    no secret can be on its way (:func:`safe_cut`); the rest is kept here and read from here."""
    BLOB_OVER = 12_000
    BODY_KEYS = ("content", "input", "result", "text", "html", "summary", "output", "prompt")

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self.path = self.folder / "web-events.jsonl"
        self.blobs = self.folder / "web-events-blobs"
        self.lock = threading.Lock()
        self.seq = self._last_seq()
        self._pending: dict[str, Any] | None = None       # text that is not on the disk yet, not redacted
        self._ends: list[tuple[int, int]] = []            # (where a fragment of it ends, the fragment's number)
        self._first = 0                   # the number of its first fragment
        self._roll_at = 8000              # its length at which some of it is stored
        self._carry = ("", "")            # (type, end) of a text that another event cut in two: a secret may go on after it
        self.on_write: Callable[[dict[str, Any], int], None] | None = None       # (stored event, its first number)
        self.parent = ""

    def _last_seq(self) -> int:
        import json
        for line in self._lines_back():
            try:
                return int(json.loads(line).get("seq", 0))
            except (ValueError, TypeError, AttributeError):
                continue
        return 0

    def _lines_back(self, size: int | None = None) -> Iterator[bytes]:
        for raw in self._raw_back(size):
            if not raw.startswith(b"ENC:"):
                yield raw
            elif (text := unseal(raw.decode("ascii", "replace").strip())) is not None:
                yield text.encode("utf-8", "replace")

    def _raw_back(self, size: int | None = None) -> Iterator[bytes]:
        """The lines of the record, last one first, without reading the whole file."""
        try:
            with open(self.path, "rb") as f:
                pos = f.seek(0, 2) if size is None else size
                rest: list[bytes] = []            # pieces of the line whose start is not read yet, last piece first
                while pos > 0:
                    step = min(262_144, pos)
                    pos -= step
                    f.seek(pos)
                    parts = f.read(step).split(b"\n")
                    if len(parts) == 1:
                        rest.append(parts[0])
                        continue
                    tail = b"".join([parts[-1], *reversed(rest)])
                    if tail.strip():
                        yield tail
                    for part in reversed(parts[1:-1]):
                        if part.strip():
                            yield part
                    rest = [parts[0]]
                last = b"".join(reversed(rest))
                if last.strip():
                    yield last
        except OSError:
            return                                # no record yet

    def _first_ts(self) -> float | None:
        import json
        try:
            with open(self.path, "rb") as f:
                for line in f:
                    try:
                        return float(json.loads(unseal(line.decode("utf-8", "replace").strip()) or "")["ts"])
                    except (ValueError, TypeError, KeyError):
                        continue
        except OSError:
            pass                                  # no record yet
        return None

    def page(self, before: int = 0, limit: int = 3000, max_bytes: int = 4_000_000, size: int | None = None) -> dict[str, Any]:
        """The newest events (older than *before*), as whole turns: about *limit* events or *max_bytes*, going back to the
        start of a turn. Turns that a rewind took back are left out, wherever in the record the rewind is."""
        import json
        out: list[dict[str, Any]] = []
        if size is None and (held := self.held()) is not None and not (before and held["seq"] >= before):
            out.append(held)
        cuts: list[tuple[int, int]] = []
        used, more = 0, False
        for raw in self._lines_back(size):
            rewound = b'"rewound"' in raw[:400]
            if before and not rewound and (m := re.match(rb'\{"seq": (\d+)', raw)) and int(m.group(1)) >= before:
                continue
            try:
                rec = json.loads(raw)
                seq = int(rec.get("seq", 0))
            except (ValueError, TypeError, AttributeError):
                continue
            if rec.get("type") == "rewound" and isinstance((rec.get("data") or {}).get("cut_seq"), int):
                cuts.append((rec["data"]["cut_seq"], seq))
            if (before and seq >= before) or any(a <= seq < b for a, b in cuts):
                continue
            full = len(out) >= limit or used >= max_bytes
            if full and (out[-1].get("type") == "user" or len(out) >= 4 * limit or used >= 4 * max_bytes):
                more = True
                break
            out.append(rec)
            used += len(raw)
        out.reverse()
        return {"events": out, "has_before": more, "first_ts": self._first_ts()}

    @staticmethod
    def _clean(value: Any) -> Any:
        from axon.features.dashboard import redact_text
        if isinstance(value, str):
            return redact_text(value)
        if isinstance(value, dict):
            return {k: EventLog._clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [EventLog._clean(v) for v in value]
        return value

    _own_numbers = False                  # events come without a number: a burst of text then has one number, not one per fragment

    def _spill(self, data: dict[str, Any]) -> dict[str, Any]:
        import hashlib
        out = {}
        for k, v in data.items():
            if k in self.BODY_KEYS and isinstance(v, str) and len(v) > self.BLOB_OVER:
                sha = hashlib.sha256(v.encode("utf-8", "replace")).hexdigest()[:20]
                try:
                    self.blobs.mkdir(parents=True, exist_ok=True)
                    target = self.blobs / f"{sha}.txt"
                    if not target.exists():
                        target.write_text(seal(v), encoding="utf-8")
                    out[k] = {"$blob": sha, "len": len(v), "head": v[:1500]}
                    continue
                except OSError:
                    pass
            out[k] = v
        return out

    def _write(self, rec: dict[str, Any], first: int = 0) -> None:
        import json
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(seal(json.dumps(rec, ensure_ascii=False, default=str)) + "\n")
        except OSError:
            pass
        if self.on_write is not None:
            try:
                self.on_write(rec, first or rec["seq"])
            except Exception:
                pass                      # the database is an index of this file: it may miss an event, the turn goes on

    # after one of these a text does not go on; any other event may land in the middle of a word
    TEXT_ENDS = {"llm_call_start", "llm_call_end", "tool_use", "user", "turn_start", "turn_end", "interrupted", "error", "idle"}

    def _redacted(self, rec: dict[str, Any]) -> dict[str, Any]:
        text = self._clean(rec["data"]["text"])
        if rec["type"] == self._carry[0]:
            before = self._clean(self._carry[1])
            text = self._clean(self._carry[1] + rec["data"]["text"])
            text = text[len(os.path.commonprefix([before, text])):]
        return {**rec, "data": {"text": text}}

    def _end_text(self) -> None:
        """The text is complete, or another event comes in between: all of it goes to the disk."""
        p, self._pending = self._pending, None
        if p is not None and p["data"]["text"]:
            self._write(self._redacted(p), self._first)
            before = self._carry[1] if self._carry[0] == p["type"] else ""
            self._carry = (p["type"], (before + p["data"]["text"])[-HELD_MOST:])

    def _roll(self, now: float) -> None:
        """Store what is safe of a text that goes on: whole fragments, so that every number means the same text here and live."""
        p = self._pending
        if p is None or not (cut := safe_cut(p["data"]["text"], [e for e, _ in self._ends], self._clean)):
            return
        text, seq = p["data"]["text"], max(n for e, n in self._ends if e <= cut)
        self._write(self._redacted({**p, "seq": seq, "data": {"text": text[:cut]}}), self._first)
        self._carry = ("", "")
        if self._own_numbers:
            self.seq += 1
        self._ends = [(e - cut, self.seq if self._own_numbers else n) for e, n in self._ends if e > cut]
        self._first = self._ends[0][1] if self._ends else self.seq + 1
        self._pending = {**p, "seq": self.seq, "data": {"text": text[cut:]}}

    def held(self) -> dict[str, Any] | None:
        """The end of a streaming text that is not on the disk yet, redacted, as an event. An empty one is none."""
        with self.lock:
            return self._redacted(self._pending) if self._pending is not None and self._pending["data"]["text"] else None

    def flush(self) -> None:
        with self.lock:
            self._end_text()

    ROLL_S = 3.0          # a long answer goes to the disk about this often, so a crash loses little of it

    def append(self, etype: str, data: dict[str, Any], ts: float | None = None, seq: int | None = None) -> None:
        """Add an event. *seq* is its number in the live stream; without one the record counts on by itself."""
        with self.lock:
            if etype in ("tool_write", "tool_output"):        # live progress only: the tool card is the record
                return
            if etype in ("text_delta", "thinking_delta"):      # one line per burst of text, not per fragment
                p, now = self._pending, ts or time.time()
                self.seq = seq or self.seq + (p is None or p["type"] != etype)
                if p is not None and p["type"] == etype:
                    p["data"]["text"] += str(data.get("text", ""))
                    p["seq"] = self.seq                        # a burst has the number of its last fragment
                    self._first = self._first if self._ends else self.seq
                    self._ends.append((len(p["data"]["text"]), self.seq))
                    if len(p["data"]["text"]) >= self._roll_at or now - p["ts"] >= self.ROLL_S:
                        self._roll(now)
                        kept = self._pending
                        kept["ts"] = now                       # looked at: not again for every fragment
                        self._roll_at = len(kept["data"]["text"]) + 8000
                    return
                self._end_text()
                self._first, self._roll_at, self._own_numbers = self.seq, 8000, seq is None
                self._pending = {"seq": self.seq, "ts": now, "type": etype, "parent": self.parent,
                                 "data": {"text": str(data.get("text", ""))}}
                self._ends = [(len(self._pending["data"]["text"]), self.seq)]
                return
            self._end_text()
            if etype in self.TEXT_ENDS:
                self._carry = ("", "")
            if etype == "llm_call_start":
                self.parent = f"call:{data.get('iteration', '')}"
            parent = data.get("tool_use_id") or data.get("id") if etype in ("tool_result", "tool_timing", "permission") else self.parent
            self.seq = seq or self.seq + 1
            body = {k: v for k, v in data.items() if k not in ("type", "ts")}
            rec = {"seq": self.seq, "ts": ts or data.get("ts") or time.time(), "type": etype, "parent": parent or "",
                   "data": self._spill(self._clean(body))}
            self._write(rec)
            if etype in ("turn_end", "interrupted", "error", "idle"):
                self.parent = ""

    def read(self, after: int = 0, limit: int = 4000) -> list[dict[str, Any]]:
        """Events after a number, oldest first. For the end of a long record use :meth:`page`."""
        import json
        held = self.held()
        out: list[dict[str, Any]] = []
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        rec = json.loads(unseal(line.strip()) or "")
                    except ValueError:
                        continue
                    if int(rec.get("seq", 0)) > after:
                        out.append(rec)
                        if len(out) >= limit:
                            return out
        except OSError:
            pass
        return [*out, held] if held is not None and held["seq"] > after else out

    def blob(self, sha: str, offset: int = 0, limit: int = 400_000) -> dict[str, Any]:
        import re as _re
        if not _re.fullmatch(r"[0-9a-f]{20}", sha or ""):
            raise DashError("invalid blob id", 400)
        try:
            text = unseal((self.blobs / f"{sha}.txt").read_text(encoding="utf-8", errors="replace")) or ""
        except OSError:
            raise DashError("blob not found", 404) from None
        chunk = text[offset:offset + limit]
        return {"text": chunk, "offset": offset, "next": offset + len(chunk), "total": len(text), "done": offset + len(chunk) >= len(text)}


def _cap(text: Any, limit: int = MAX_EVENT_TEXT) -> tuple[str, int]:
    s = text if isinstance(text, str) else str(text if text is not None else "")
    return (s[:limit], len(s)) if len(s) > limit else (s, len(s))


def web_event(ev: Any) -> dict[str, Any] | None:
    """The SDK's JSON form of an agent event, with the extra fields the page shows."""
    from axon.features.sdk import _jsonable, event_to_dict
    d = event_to_dict(ev)
    if d is None:
        return None
    cls = type(ev).__name__
    if cls == "ToolExecutionResult":
        d["content"], total = _cap(d.get("content"))
        if total > MAX_EVENT_TEXT:
            d["truncated_from"] = total
        d["changes"] = _jsonable(getattr(ev, "changes", ()))
    elif cls == "ToolExecutionStart":
        d["rationale"] = getattr(ev, "rationale", "")
        d["parse_error"] = getattr(ev, "parse_error", "")
    elif cls == "CompactionEvent":
        d["summary"] = str(d.get("summary") or "")[:4000]
    return d


# ─── runtimes ───────────────────────────────────────────────────────────────

class _Slot:
    """One request that waits for the person. ``ask`` is the event the page drew its card from."""

    def __init__(self, kind: str, ask: dict[str, Any], args_hash: str) -> None:
        self.kind = kind                  # approval, question or elicit
        self.ask = ask
        self.args_hash = args_hash
        self.event = threading.Event()
        self.value: Any = None            # the answer, once there is one


class AlreadySettled(DashError):
    """A second answer to a request. ``data`` goes to the page: what was chosen, and by whom."""

    def __init__(self, row: dict[str, Any]) -> None:
        by, choice = str(row["answered_by"]), str(row["choice"])
        text = {"stop": "This request ended when the turn was stopped.",
                "timeout": "Nobody answered this request in time, so it was refused.",
                BY_A_RULE: "A rule that was just added allows this, so it does not need an answer any more.",
                RESTART: "Axon was restarted before this was answered, so it may not have run."}.get(by)
        super().__init__(text or f"This was already answered on {by}: {CHOICE_WORDS.get(choice, choice)}.", 409)
        self.data = {"choice": choice, "by": by}


def open_dash_core(owner: str = "dashboard") -> RuntimeCore:
    """The runtime of a dashboard server, cleaned up after a crash. Raises StoreError with a text for the person."""
    from axon.runtime.api import open_core
    core = open_core(owner=owner, clean=EventLog._clean)
    try:
        core.store.tidy()
        core.recover(EventLog)
    except BaseException:
        core.close()
        raise
    return core


class Runtime:
    """One agent shown in the page. ``external`` runtimes are the REPL's own agent (mirrored, never rebuilt)."""

    def __init__(self, key: str, agent: Any, workspace: Path, *, external: bool = False,
                 close: Callable[[], None] | None = None, core: RuntimeCore | None = None) -> None:
        self.key = key
        self.agent = agent
        self.workspace = Path(workspace)
        self.live_out: dict[str, dict[str, Any]] = {}      # commands that run now: what they printed last
        self._out_lock = threading.Lock()
        self._output_orig: Callable[[str, str], None] | None = None
        self.external = external
        self.hub = EventHub()
        self.core = core or RuntimeCore(Store(clean=EventLog._clean))      # without a server: the same tables, in memory
        self.run_id: str | None = None    # the run that goes on, and what of it is still to begin: (run, its text)
        self._next_run: tuple[str | None, str] | None = None
        self._numbered: EventLog | None = None           # the record that the live numbers go on from
        self._stopped: set[str] = set()   # runs that Stop was pressed for
        self._queued: dict[int, str] = {}                # queue item -> the stored message it came from
        self._taking: dict[int, str] = {}                # the same, for the queued turn that runs now
        self._rules_made = 0              # answers that made a rule, which may cover other requests
        self.server_calls: dict[str, tuple[str, float]] = {}       # calls to MCP servers that run now: (server, since)
        self.pending: dict[str, _Slot] = {}
        self.ask_lock = StopSafeLock()                   # a request and its announcement change together
        self.lock = threading.Lock()
        self.turn_active = False          # a web-started turn loop is running
        self.cmd_thread: threading.Thread | None = None
        self.cmd_job: Any = None
        self.context: dict[str, Any] = {}
        self.last_result: dict[str, Any] = {}
        self._orig: Callable[[Any], None] | None = None
        self._started = False
        self._close = close
        self.attached = False
        self._waking = False
        self._log: EventLog | None = None
        self._log_sid = ""
        self._next_display: str | None = None
        self._run_turn_orig: Any = None
        self.hub.prepare = self._number_from_log
        self.hub.sink = self._to_log
        self.hub.before_commit = lambda: self._log.flush() if self._log is not None else None
        self.core.attach(self)
        self._notify_fn: Callable[[dict[str, Any]], None] | None = None

    def _on_notify(self, event: dict[str, Any]) -> None:
        """A notification-sink event (features/notify.py) for this session becomes one page event."""
        sid = str(event.get("session") or "")
        if not sid or sid == self.session_id:
            self.hub.emit("notify", {"event": event})

    def hear_notifications(self) -> None:
        try:
            from axon.features import notify
            if self._notify_fn is None:
                self._notify_fn = self._on_notify
            notify.add_listener(self._notify_fn)
            notify.remember(getattr(self.agent, "settings", None))
        except Exception:
            pass

    # ── the replayable record ──
    def event_log(self) -> EventLog | None:
        sid = self.session_id
        if not sid:
            return None
        if self._log is None or self._log_sid != sid:
            if self._log is not None:
                self._log.flush()
            try:
                folder = Path(self.agent.session._file(sid)).parent
            except Exception:
                return None
            with contextlib.suppress(StoreError):        # whoever ran this chat before may have died since this server started
                self.core.recover(EventLog, only=sid)
            self._log, self._log_sid = EventLog(folder), sid
            self._log.on_write = lambda rec, first: self.core.store.add_event(
                sid, (rec["seq"], rec["type"], {**rec["data"], "ts": rec["ts"]}), self.run_id, first, clean=False)
        return self._log

    def _number_from_log(self) -> None:
        """The live numbers go on from the record of the session the agent is in now."""
        log = self.event_log()
        if log is not None and log is not self._numbered:
            self._numbered = log
            self.hub.start_at(log.seq)                   # also when the database cannot be used
            self.hub.start_at(self.core.store.add_session(self._log_sid, str(self.workspace), str(self.agent.session._file(self._log_sid)), log.seq))

    def _to_log(self, kind: str, d: dict[str, Any], seq: int) -> None:
        log = self.event_log()
        if log is not None:
            log.append(kind, {k: v for k, v in d.items() if k not in ("type",)}, d.get("ts"), seq)

    def record(self, kind: str, data: dict[str, Any]) -> None:
        """Add an event to the record without sending it to the page (shell commands run from the Shell panel)."""
        with self.hub.order:
            self.hub._prepare()
            log = self.event_log()
            if log is not None:
                log.append(kind, data, None, self.hub.take())

    def snapshot(self, before: int = 0, limit: int = 3000) -> dict[str, Any]:
        """A page of the record, and the number the live stream goes on from after it."""
        with self.hub.order:                       # nothing gets a number while the held text and the size are read
            self.hub._prepare()
            log, seq, size, held = self.event_log(), self.hub.seq, 0, None
            if log is not None:
                held = log.held()
                with contextlib.suppress(OSError):  # no record yet
                    size = log.path.stat().st_size
        page = log.page(before, limit, size=size) if log is not None else {"events": [], "has_before": False, "first_ts": None}
        if held is not None and not (before and held["seq"] >= before):
            page["events"].append(held)
        return {**page, "seq": seq, "epoch": self.hub.epoch}

    # ── the run: every change of its state is stored with the event that tells about it ──
    def _tell(self, kind: str, data: dict[str, Any], commit: Callable[[tuple[int, str, dict[str, Any]]], Any]) -> None:
        """Send an event and store the change with it. A database that cannot be written does not stop a turn: the event goes
        out anyway. (Approvals and new messages do not come this way; without a stored record they are refused.)"""
        try:
            self.hub.emit(kind, data, lambda n, d: commit((n, kind, d)))
        except (StoreError, IllegalTransition):
            self.hub.emit(kind, data)

    def _store(self, kind: str, data: dict[str, Any], commit: Callable[[tuple[int, str, dict[str, Any]]], Any]) -> Any:
        """Store a change with an event that only the database keeps; the page learns it from its other events."""
        with self.hub.order:
            self.hub._prepare()
            out = commit((self.hub.seq + 1, kind, {**data, "ts": time.time()}))
            self.hub.take()
            return out

    def _move(self, run: str | None, state: str, **why: str) -> None:
        if run is not None:
            with contextlib.suppress(StoreError, IllegalTransition):
                self._store("run_state", {"run": run, "state": state}, lambda ev: self.core.store.move_run(run, state, event=ev, **why))

    def _end_run(self, run: str | None, state: str, kind: str = "", data: dict[str, Any] | None = None, **why: str) -> None:
        """The run is over; *kind* and *data* are the event that says so, if the page gets one."""
        if run is not None and (run in self._stopped or state == S.CANCELLED):
            if run not in self._stopped:
                self._move(run, S.CANCELLING)
            state = S.CANCELLED
        if run is not None:
            self._stopped.discard(run)
        if not kind:
            self._move(run, state, **why)
        elif run is None:
            self.hub.emit(kind, data)
        else:
            self._tell(kind, {**(data or {}), "run": run}, lambda ev: self.core.store.move_run(run, state, event=ev, **why))

    def _new_run(self, client: str, inputs: list[str]) -> str | None:
        """A turn that no send prepared: typed in the terminal, or made of queued messages."""
        try:
            return self._store("run_state", {"state": S.STARTING}, lambda ev: self.core.store.add_run(
                self.session_id, boot=self.core.boot_id, client=client, input_ids=inputs, event=ev))
        except StoreError:
            return None

    def queued_inputs(self) -> set[str]:
        """The stored messages that wait in the agent's own queue."""
        return set(self._queued.values())

    def _sync_queue(self) -> None:
        """Messages that left the agent's queue were given to the turn that runs now."""
        queue = getattr(self.agent, "message_queue", None)
        waiting = queue.unrecorded_ids() if queue is not None else set()
        detached = getattr(queue, "detached", set())
        for item, iid in list(self._queued.items()):
            if item not in waiting and self._queued.pop(item, None) and item not in detached:
                self._input_ended(iid, S.INPUT_STARTED)

    def _recorded(self) -> None:
        """What the running turn was given is in the transcript now: the stored copies can go."""
        if self.run_id is not None:
            with contextlib.suppress(StoreError):
                self.core.store.recorded(self.run_id)
        self._sync_queue()

    def _input_ended(self, iid: str, state: str) -> bool:
        with contextlib.suppress(StoreError):
            return bool(self._store("input_state", {"input": iid, "state": state}, lambda ev: self.core.store.end_input(
                self.session_id, iid, state, self.run_id if state == S.INPUT_STARTED else None, ev)))
        return False

    def remove_queued(self, item: int) -> bool:
        """Take back a message that waits in the queue."""
        if not self.agent.message_queue.remove(item):
            return False
        if iid := self._queued.pop(item, None):
            self._input_ended(iid, S.INPUT_REMOVED)
        return True

    def queue_op(self, op: str, item: int | None = None, text: str = "") -> dict[str, Any]:
        """Edit, drop, reorder, send-now or release the person's waiting messages (``agent.queue_ops.OPS``)."""
        from axon.agent import queue_ops
        queue = self.agent.message_queue
        if op == "drop" and item is not None:
            done = self.remove_queued(item)
            return {"ok": done, "message": f"Removed #{item}" if done else f"No queued message #{item} to remove."}
        if op == "clear":
            for it in queue.yours():
                self.remove_queued(it.id)
            return {"ok": True, "message": "Queue cleared"}
        if op == "now":
            if item is None or not queue.first(item):
                return {"ok": False, "message": f"No queued message #{item} to send."}
            done, said = True, f"Sending #{item} now"
            if self.busy:
                self.cancel()               # the turn loop takes the first waiting message next
        else:
            with from_client():
                done, said = queue_ops.apply(self.agent, op, item, text)
        if done and op == "edit" and item is not None and (iid := self._queued.get(item)):
            with contextlib.suppress(StoreError):
                self.core.store.edit_input(self.session_id, iid, text.strip())
        if done and op in ("now", "send") and not self.external:
            with self.lock:                  # nothing runs that would take it: start a turn
                start = not self.busy
                self.turn_active = self.turn_active or start
            if start:
                threading.Thread(target=self._turn_loop, args=(None, None), name="axon-dash-turn", daemon=True).start()
        return {"ok": done, "message": said}

    def runs_call_to(self, server: str) -> float:
        """Since when a call of this chat to an MCP server runs (0: none does)."""
        return max((t for s, t in list(self.server_calls.values()) if s == server), default=0.0)

    # ── wiring ──
    def attach(self) -> None:
        if self.attached:
            return
        self._orig = getattr(self.agent, "on_event", None)
        self.agent.on_event = self._tee
        self.agent.on_held_event = self._publish      # a fan-out holds events back from the terminal, not from the page
        self.agent.on_held_replay = self._terminal_only
        self.agent.background_mirror = self._publish  # Ctrl+B takes on_event; the page goes on following
        self._output_orig = getattr(self.agent, "on_tool_output", None)
        self.agent.on_tool_output = self._tool_output
        self.attached = True
        self.hear_notifications()
        self.hook_turns()
        if self.external:
            from axon.ui.repl_inbox import INBOX
            INBOX.on_session_change = self._live_session_changed

    def _live_session_changed(self, session: str) -> None:
        """The terminal moved to another chat or folder: open pages follow it."""
        self.hub.emit("session_changed", {"session": session, "workspace": str(getattr(self.agent.settings, "workspace", ""))})

    def hook_turns(self) -> None:
        """Wrap ``agent.run_turn`` so every turn, whoever starts it (the terminal's prompt, this page, a queued
        message), is announced and closed the same way: user, turn_start, ..., turn_end, idle."""
        if getattr(self, "_run_turn_orig", None) is not None:
            return
        orig = getattr(self.agent, "run_turn", None)
        if orig is None:
            return
        self._run_turn_orig = orig
        if (queue := getattr(self.agent, "message_queue", None)) is not None:
            queue.on_commit = self._recorded

        def run_turn(user_input: str, **typed: Any) -> Any:          # typed_text and origin pass through
            with storage.for_session(getattr(getattr(self.agent, "settings", None), "workspace", None) or self.workspace, self.session_id):
                return run_here(user_input, **typed)

        def run_here(user_input: str, **typed: Any) -> Any:
            shown, self._next_display = self._next_display, None
            run, ready = None, self._next_run
            if ready is not None and ready[1] == user_input:
                run, self._next_run = ready[0], None
            before, over = self.run_id if self.run_id != run else None, False
            if run is None:
                run = self._new_run("terminal" if self.external else "agent", [])
            self.run_id = run
            with self._out_lock:
                self.live_out.clear()             # of calls that a Stop cut short
            try:
                if self.agent.__dict__.get("_turn_origin") == "agent":      # started by subagents: nobody typed it
                    self.hub.emit("note", {"message": shown or "Reading messages from subagents"})
                else:
                    shown = user_input if shown is None else shown
                    self.hub.emit("user", {"text": shown[:20000], "chars": len(shown)})
                if run is None:
                    self.hub.emit("turn_start", {})
                else:
                    self._tell("turn_start", {"run": run}, lambda ev: self.core.store.move_run(run, S.RUNNING, event=ev))
                self._sync_queue()                       # the terminal takes queued messages by itself
                if run in self._stopped:                 # Stop was pressed while it began
                    raise KeyboardInterrupt
                t0 = time.time()
                res = orig(user_input, **typed)
            except KeyboardInterrupt:
                self.last_result = {"stop": "interrupted"}
                from axon.agent.evidence import ledger, summary
                data = {"message": "Stopped.", "verification": summary(ledger(self.agent))}
                over = True
                self._end_run(run, S.CANCELLED, "interrupted", data)
                raise
            except BaseException as e:
                self.last_result = {"stop": "error"}
                over = True
                self._end_run(run, S.FAILED, "error", {"message": f"{type(e).__name__}: {e}"}, error=f"{type(e).__name__}: {e}")
                raise
            else:
                over = True
                try:
                    from axon.features.sdk import result_to_dict
                    rd = result_to_dict(self.agent, res, time.time() - t0)
                    rd["result"], _ = _cap(rd.get("result"), 200_000)
                    self.last_result = {"stop": rd.get("stop_reason"), "cost": rd.get("cost_usd"), "is_error": rd.get("is_error")}
                    self._end_run(run, S.FAILED if rd.get("is_error") else S.COMPLETED, "turn_end", rd, stop_reason=str(rd.get("stop_reason") or ""))
                except Exception:
                    self._end_run(run, S.COMPLETED, "turn_end", {"stop_reason": "end_turn"}, stop_reason="end_turn")
                return res
            finally:
                if not over:                             # a stop landed between the two lines that would have said so
                    self._end_run(run, S.CANCELLED)
                self.server_calls.clear()
                self._sync_queue()
                self.run_id = before
                self.hub.emit("idle", {"queue": len(getattr(self.agent, "message_queue", []) or [])})

        self.agent.run_turn = run_turn
        if not self.external:                         # the terminal wakes its own lead; here the page is the person
            self.agent.person_present = True
            self.agent.on_agent_message = self.wake

    def unhook_turns(self) -> None:
        orig = getattr(self, "_run_turn_orig", None)
        if orig is not None:
            try:
                del self.agent.run_turn          # back to the class's method
            except AttributeError:
                pass
            self._run_turn_orig = None
            if (queue := getattr(self.agent, "message_queue", None)) is not None:
                queue.on_commit = None
        if getattr(self.agent, "on_agent_message", None) == self.wake:
            self.agent.on_agent_message, self.agent.person_present = None, False

    def detach(self) -> None:
        if self.attached and getattr(self.agent, "on_event", None) == self._tee:
            self.agent.on_event = self._orig
        if self.attached:
            self.agent.on_held_event = None
            self.agent.on_held_replay = None
            self.agent.background_mirror = None
            if getattr(self.agent, "on_tool_output", None) == self._tool_output:
                self.agent.on_tool_output = self._output_orig
        self.unhook_turns()
        self.attached = False

    def _tee(self, ev: Any) -> None:
        self._terminal_only(ev)             # the terminal renderer first; its KeyboardInterrupt (cancel) must propagate
        self._publish(ev)

    def _terminal_only(self, ev: Any) -> None:
        if self._orig is not None:
            self._orig(ev)

    def _publish_live_write(self, ev: Any) -> None:
        """A file the model is writing: a throttled ``tool_write`` event (path, lines so far, tail of the text) per
        streaming call, so the page can show it live. Never stored in the replay record; the tool card replaces it."""
        cls = type(ev).__name__
        if cls not in ("ToolUseStart", "ToolArgsDelta", "ToolUseComplete"):
            return
        try:
            lw = getattr(self, "_lw_tracker", None)
            if lw is None:
                from axon.agent.live_write import LiveWriteTracker
                lw = self._lw_tracker = LiveWriteTracker(interval=0.2)
            if cls == "ToolUseStart":
                lw.start(ev.id, ev.name)
            elif cls == "ToolUseComplete":
                lw.finish(ev.id)
            else:
                snap = lw.feed(ev.id, ev.fragment)
                if snap and snap.get("path"):
                    self.hub.emit("tool_write", {"id": ev.id, **snap})
        except Exception:
            pass

    OUTPUT_TAIL = 2000        # what the page shows of a command that still runs: its last lines

    def _tool_output(self, call_id: str, chunk: str) -> None:
        """New output of a running command. Every event holds the whole tail, so one that is missed costs nothing, and they
        come less often the longer the command runs, so a talkative one does not push the turn out of the replay buffer."""
        if self._output_orig is not None:
            self._output_orig(call_id, chunk)
        with self._out_lock:
            o = self.live_out.setdefault(call_id, {"raw": "", "lines": 0, "t0": time.monotonic(), "at": 0.0, "timer": None})
            o["lines"] += chunk.count("\n")
            o["raw"] = (o["raw"] + chunk)[-4 * self.OUTPUT_TAIL:]
            now = time.monotonic()
            wait = o["at"] + (0.25 if now - o["t0"] < 20 else 1.0 if now - o["t0"] < 120 else 3.0) - now
            if o["timer"] is None and wait > 0:
                o["timer"] = t = threading.Timer(wait, self._send_output, (call_id,))
                t.daemon = True
                t.start()
        if wait <= 0:
            self._send_output(call_id)

    def _send_output(self, call_id: str) -> None:
        with self._out_lock:
            o = self.live_out.get(call_id)
            if o is None:                                 # it has ended meanwhile
                return
            o["timer"], o["at"] = None, time.monotonic()
            shown = self._output_event(call_id, o)
        self.hub.emit("tool_output", shown)

    def _output_event(self, call_id: str, o: dict[str, Any]) -> dict[str, Any]:
        from axon.features.dashboard import redact_text
        lines = [ln.rstrip("\r").rsplit("\r", 1)[-1] for ln in strip_ansi(o["raw"]).split("\n")]      # a progress bar shows its newest state
        return {"id": call_id, "text": redact_text("\n".join(lines))[-self.OUTPUT_TAIL:], "lines": o["lines"]}

    def _publish(self, ev: Any) -> None:
        """Send one agent event to the page."""
        if type(ev).__name__ == "ToolExecutionResult":
            with self._out_lock:
                self.live_out.pop(str(getattr(ev, "id", "")), None)
        self._publish_live_write(ev)
        try:
            d = web_event(ev)
        except Exception:
            d = None
        if d is None:
            return
        t = d["type"]
        if t in ("llm_call_end", "cache_status"):
            used = d.get("context_used") or d.get("context_tokens")
            win = d.get("context_window")
            if used and win:
                self.context = {"used": int(used), "window": int(win), "pct": round(100 * int(used) / int(win), 1)}
        change = self._call_change(t, d)
        if change is None:
            self.hub.emit(t, d)
        else:
            self._tell(t, d, change)
        if t == "steer":
            self._sync_queue()

    def _call_change(self, t: str, d: dict[str, Any]) -> Callable[[tuple[int, str, dict[str, Any]]], Any] | None:
        """What an event says about a tool call. The agent sends "permission" before it runs one and goes on when this is
        stored, so after a crash a call that is still ``pending`` did not run, unless that write failed."""
        store, sid, cid = self.core.store, self.session_id, str(d.get("id") or d.get("tool_use_id") or "")
        if t == "tool_use":
            if d.get("server"):
                self.server_calls[cid] = (str(d["server"]), time.monotonic())
            return lambda ev: store.add_tool_call(sid, cid, str(d.get("name")), S.args_hash(str(d.get("name")), d.get("input")),
                                                  boot=self.core.boot_id, run_id=self.run_id, event=ev)
        if t == "permission":
            state = S.TOOL_FAILED if d.get("outcome") == "deny" else S.TOOL_RUNNING
        elif t == "tool_result":
            self.server_calls.pop(cid, None)
            state = S.TOOL_FAILED if d.get("is_error") else S.TOOL_COMPLETED
        else:
            return None
        return lambda ev: store.set_tool_call(sid, cid, state, event=ev)

    @property
    def session_id(self) -> str:
        try:
            return str(self.agent.session.active_session_id or "")
        except Exception:
            return ""

    @property
    def busy(self) -> bool:
        return bool(getattr(self.agent, "busy", False)) or self.turn_active or (
            self.cmd_thread is not None and self.cmd_thread.is_alive())

    # ── state for the page ──
    def _recorded_cost(self) -> float:
        """What the session's transcript (and its sub-agents') recorded as spent: the same figure the Sessions page shows."""
        try:
            store = self.agent.session
            sid = str(store.active_session_id).rsplit("_sub_", 1)[0]
            files = [store._file(sid), *store._subagent_files(sid)]
            sig = tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files if f.exists())
            cached = getattr(self, "_rec_cost", None)
            if cached and cached[0] == sig:
                return cached[1]
            from axon.session.store import iter_records
            total = 0.0
            for f in files:
                for rec in iter_records(f):
                    d = rec.get("data")
                    if rec.get("type") == "assistant_turn" and isinstance(d, dict) and isinstance(d.get("cost"), (int, float)):
                        total += float(d["cost"])
            self._rec_cost = (sig, total)
            return total
        except Exception:
            return 0.0

    def state(self) -> dict[str, Any]:
        a = self.agent
        s = a.settings
        todos: list[dict[str, Any]] = []
        try:
            todos = [{"content": t.content, "status": t.status, "active": t.active_form} for t in a.todos.items]
        except Exception:
            pass
        queue: list[dict[str, Any]] = []
        queue_auto = 0               # subagents' and Axon's own messages are counted, never listed as the person's
        try:
            queue = [{"id": i.id, "text": i.text[:400], "steer": bool(getattr(i, "steer", False)),
                      "held": bool(getattr(i, "held", False)), "origin": getattr(i, "origin", "user")} for i in a.message_queue.yours()]
            queue_auto = len(a.message_queue) - len(queue)
        except Exception:
            pass
        try:
            cost = float(a.get_combined_cost())
        except Exception:
            cost = 0.0
        cost = max(cost, self._recorded_cost())      # a resumed session's ledger is empty or unpriced; the transcript has the truth
        bg = []
        try:
            from axon.ui.agent_panel import page_rows
            bg = page_rows(a)
        except Exception:
            pass
        with self.ask_lock:             # together: a page compares the number of a card it shows with this one
            with self.hub.order:
                self.hub._prepare()
                seq = self.hub.seq
            asks = self.asks_state()
        return {"key": self.key, "session": self.session_id, "busy": self.busy, "external": self.external,
                "mode": s.mode, "model": s.model, "effort": getattr(s, "effort", ""), "workspace": str(self.workspace),
                "queue": queue, "queue_auto": queue_auto, "todos": todos, "context": self.context, "cost": cost, "seq": seq, "epoch": self.hub.epoch,
                **asks, "background": bg,
                "thinking": bool(getattr(s, "thinking", False)), "last": self.last_result,
                "sandbox": bool(getattr(s, "sandbox_enabled", False)),
                "goal": self._goal_state(), "budget": self._budget_state(),
                "suggestion": str(getattr(a, "next_suggestion", "") or ""),
                "run": self.run_id or "", "unsent": self.unsent(), "output": self._outputs()}

    def _outputs(self) -> list[dict[str, Any]]:
        with self._out_lock:
            return [self._output_event(i, o) for i, o in self.live_out.items()] if self.busy else []

    def unsent(self) -> list[dict[str, Any]]:
        """Messages a crash left behind: the page shows them, and the person sends them or takes them back."""
        try:
            return self.core.waiting(self.session_id)
        except StoreError:
            return []

    def _budget_state(self) -> dict[str, Any]:
        """The spend cap for the composer chip: one short chip, and what a paused session says (agent/budget_pause.py)."""
        try:
            from axon.agent import budget_pause as bp
            d = bp.describe(self.agent)
            return {"chip": bp.chip(self.agent), "paused": d["paused"], "message": d["message"],
                    "limit": d["session_limit"], "remaining": d["session_remaining"]}
        except Exception:
            return {"chip": "", "paused": False, "message": ""}

    def _goal_state(self) -> dict[str, Any] | None:
        """The active done-when goal for the composer's goal chip (agent/goal.py); None when none is set."""
        try:
            from axon.agent import goal as G
            text = G.goal_text(self.agent)
            if not text:
                return None
            last = getattr(self.agent, "goal_last", None)
            return {"text": text[:300], "rounds": G.goal_rounds(self.agent), "last": last if isinstance(last, dict) else None}
        except Exception:
            return None

    # ── requests that wait for the person ──
    WAIT_SLICE_S = 0.5

    def asks_state(self) -> dict[str, Any]:
        """What waits for an answer right now: the ids, and the events a page needs to draw the cards again."""
        with self.ask_lock:
            return {"pending": list(self.pending), "asks": [dict(s.ask) for s in self.pending.values()]}

    def _wait_for(self, kind: str, data: dict[str, Any], refusal: Any, args: tuple[str, Any] | None = None) -> Any:
        """Show a request and wait until someone settles it. However the wait ends, nothing stays pending. The answer counts
        only as the database has it, and only for the same *args* (tool, arguments): anything that goes wrong is a refusal."""
        aid, by, covered = secrets.token_hex(6), "stop", allowed_now() if kind == "approval" else None
        name, given = args or (kind, data)
        bound = S.args_hash(name, given)
        try:
            with self.ask_lock:
                if self.run_id is not None and self.run_id in self._stopped:
                    return refusal
                ask = {"id": aid, **data, "args_hash": bound, **({"options": S.permission_options()} if kind == "approval" else {})}
                slot = _Slot(kind, {**ask, "type": kind + "_request"}, bound)
                self.pending[aid] = slot
                try:
                    slot.ask["seq"] = self.hub.emit(kind + "_request", ask, lambda n, d: self.core.store.add_request(
                        aid, self.session_id, boot=self.core.boot_id, run_id=self.run_id, kind=kind, tool=name, args_hash=bound, payload=data,
                        expires=time.time() + APPROVAL_TIMEOUT_S, event=(n, kind + "_request", d)))
                except StoreError:
                    del self.pending[aid]
                    self.hub.emit("note", {"message": "Axon could not save a request for your answer, so it was refused. Check that the disk is not full."})
                    return refusal
            end = time.monotonic() + APPROVAL_TIMEOUT_S
            # In short waits: an interrupt sent to this thread is only raised between them.
            while not slot.event.wait(min(self.WAIT_SLICE_S, max(0.0, end - time.monotonic()))):
                if time.monotonic() >= end:
                    by = "timeout"
                    break
                if covered is not None and self._rules_made and covered():
                    with contextlib.suppress(DashError):         # answered in this moment: that answer stands
                        self.settle(aid, kind, "once", BY_A_RULE)
        finally:
            with contextlib.suppress(DashError):          # normally it is settled already, and this does nothing
                self.settle(aid, kind, refusal, by)
        try:
            row = self.core.store.request(aid)
        except StoreError:
            row = None
        kept = row is not None and row["state"] == S.SELECTED and row["args_hash"] == S.args_hash(name, given)
        return slot.value if kept else refusal

    def settle(self, aid: str, kind: str, value: Any, by: str, args_hash: str | None = None) -> None:
        """Answer a request. The first answer counts and is announced; every later one gets a 409 that names it."""
        if kind == "approval":
            choice = value
        elif kind == "question":
            choice = ", ".join(value) if value else "skip"
        else:
            choice = value["action"]
        state = S.CANCELLED if by == "stop" else S.EXPIRED if by == "timeout" else S.SELECTED
        with self.ask_lock:
            slot = self.pending.get(aid)
            if slot is not None and slot.kind != kind:
                raise DashError(f"that request does not take this kind of answer ({slot.kind})", 409)
            if slot is None:
                raise self._why_not(aid)
            out = {"approval": {"choice": value, "tool": slot.ask.get("tool")}, "question": {"labels": value}, "elicit": {"action": choice}}[kind]
            said = {"id": aid, **out, "by": by}
            try:
                self.hub.emit(kind + "_resolved", said, lambda n, d: self.core.store.settle_request(
                    aid, state, choice=choice, by=by, answer=out, args_hash=args_hash, event=(n, kind + "_resolved", d)))
            except ArgumentsChanged as e:
                raise DashError(str(e) + " Look at the request again.", 409) from None
            except AlreadyAnswered as e:                   # it ran out in this moment; the thread that waits ends it
                raise AlreadySettled(e.row) from None
            except (StoreError, KeyError):
                if state == S.SELECTED:                    # it goes on waiting; the person can try again
                    raise DashError("Axon could not save your answer, so nothing was allowed. Check that the disk is not full, then answer again.", 503) from None
                self.hub.emit(kind + "_resolved", said)    # refused, whatever the database says
            del self.pending[aid]
            slot.value = value
            if kind == "approval" and value in ("always", "rule"):
                self._rules_made += 1
            slot.event.set()

    def _why_not(self, aid: str) -> DashError:
        try:
            row = self.core.store.request(aid)
        except StoreError:
            row = None
        return AlreadySettled(row) if row is not None and row["choice"] else DashError("no pending request with that id", 404)

    def approver(self, tool: str, args: dict[str, Any], decision: Any) -> str:
        import json
        from axon.ui.approve import call_words
        shown, total = _cap(json.dumps(args, ensure_ascii=False, default=str), 6000)
        hard = bool(getattr(decision, "hard", False))     # an ask that must come back every time
        perms = getattr(self.agent, "permissions", None)
        try:                                              # what "in this chat" and "always" cover, worked out where it is applied
            rule = "" if hard else str(perms.narrow_rule_for(tool, args, Path(self.agent.settings.workspace)))
        except Exception:
            rule = ""
        chat_rule = "Edit" if rule.startswith("Edit(") else rule      # file changes as a whole, but never every command
        grant = getattr(perms, "grant_session", None)     # the engine's own "this session", where a * in a command stays a plain *
        if grant and not hard:
            try:
                chat_rule = str(perms.session_rule_for(tool, args, Path(self.agent.settings.workspace)) or "")
            except Exception:
                chat_rule = ""
        name, rows = call_words(tool, args)
        choice = str(self._wait_for("approval", {"tool": tool, "name": name, "rows": [[k, v[:ARG_CAP]] for k, v in rows[:200]], "input": shown, "truncated": total > 6000, "hard": hard, "rule": rule, "chat_rule": chat_rule,
                                                 "reason": str(getattr(decision, "reason", "") or ""),
                                                 "args": _small_args(args)}, "deny", (tool, args)))
        if choice == "always" and chat_rule:
            with contextlib.suppress(Exception):
                grant(tool, args) if grant else perms.add_session_rule("allow", chat_rule)
            return "once"
        return "once" if hard and choice in ("always", "rule") else choice

    def answer(self, aid: str, choice: str, by: str = THIS_COMPUTER, args_hash: str | None = None) -> None:
        if choice not in APPROVAL_CHOICES:
            raise DashError("choice must be once, always, rule or deny")
        self.settle(aid, "approval", choice, _name(by), args_hash)

    def ask(self, q: dict[str, Any], index: int, total: int) -> list[str] | None:
        """AskUserQuestion for a page-driven session: the question card in the page answers it."""
        picked = self._wait_for("question", {"question": q.get("question", ""), "header": q.get("header", ""),
                                             "options": q.get("options", []), "multi": bool(q.get("multiSelect")),
                                             "index": index, "total": total}, None)
        return picked if isinstance(picked, list) else None

    def answer_question(self, qid: str, labels: list[str] | None, by: str = THIS_COMPUTER) -> None:
        self.settle(qid, "question", labels, _name(by))

    def elicit(self, server: str, params: dict[str, Any]) -> dict[str, Any]:
        """An MCP server asks for input mid-task: the page shows a form (or a link to open) and waits for the answer.
        The server's connection is shared by every chat, so the question goes to the chat whose call to it runs (the newest,
        when there are several)."""
        asker = max(self.core.hosts(), key=lambda h: h.runs_call_to(server), default=self)
        if asker is not self and asker.runs_call_to(server) > self.runs_call_to(server):
            return asker.elicit(server, params)
        schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), dict) else {}
        required = set(schema.get("required") or [])
        fields = []
        for key, f in list((schema.get("properties") or {}).items())[:30]:
            f = f if isinstance(f, dict) else {}
            fields.append({"key": str(key), "label": str(f.get("title") or key)[:120], "type": str(f.get("type") or "string"),
                           "description": str(f.get("description") or "")[:300], "enum": [str(e) for e in (f.get("enum") or [])][:50],
                           "default": f.get("default"), "required": key in required})
        url = str(params.get("url") or "")
        val = self._wait_for("elicit", {"server": server, "message": str(params.get("message") or "")[:2000],
                                        "mode": str(params.get("mode") or "form"), "url": url if url.startswith(("http://", "https://")) else "",
                                        "fields": fields}, {"action": "cancel"})
        out: dict[str, Any] = {"action": val["action"]}
        if val["action"] == "accept" and fields and isinstance(val.get("content"), dict):
            out["content"] = {k: v for k, v in val["content"].items() if k in {f["key"] for f in fields}}
        return out

    def answer_elicit(self, eid: str, action: str, content: Any, by: str = THIS_COMPUTER) -> None:
        if action not in ("accept", "decline", "cancel"):
            raise DashError("action must be accept, decline or cancel")
        self.settle(eid, "elicit", {"action": action, "content": content}, _name(by))

    def _refuse_waiting(self) -> None:
        """Stop: everything that waits for an answer is refused."""
        with self.ask_lock:
            for aid, slot in list(self.pending.items()):
                self.settle(aid, slot.kind, {"approval": "deny", "question": None, "elicit": {"action": "cancel"}}[slot.kind], "stop")

    def install_web_tools(self) -> None:
        """Interactive tools ask through the page instead of the terminal's pickers."""
        try:
            tool = self.agent.registry.get("AskUserQuestion")
            tool._ask = self.ask
            tool._interactive = lambda: True
        except Exception:
            pass

    # ── turns ──
    def send(self, line: str, display: str | None = None, steer: bool = True, typed: dict[str, Any] | None = None, *,
             client_id: str | None = None, client: str = "") -> dict[str, Any]:
        """Start a turn, or queue the message when one is running (like typing during a turn in the terminal).
        ``display`` is what the person typed, before mentions and attachments became part of ``line``; it is also what
        automatic memory reads, unless ``typed`` (run_turn's ``typed_text`` and ``origin``) says otherwise.

        The message is stored before anything happens to it. *client_id* is the sender's own id for it: the same one again
        gets the first answer again, and starts nothing."""
        if typed is None:
            typed = {"typed_text": display, "origin": "user"} if display else {}
        shown = line if display is None else display

        def accept(ev: tuple[int, str, dict[str, Any]], run: bool) -> tuple[dict[str, Any], bool]:
            return self.core.store.accept_input(self.session_id, line, boot=self.core.boot_id, key=client_id, text_hash=S.args_hash("message", shown),
                                                shown=shown, typed={"display": display, **typed}, steer=steer, client=client, run=run, event=ev)
        with self.lock:
            run, new = not self.busy, False
            self.turn_active = self.turn_active or run        # busy from here on, also while the message is stored
            try:
                row, new = self._store("input_state", {"state": S.INPUT_QUEUED}, lambda ev: accept(ev, run))
            except KeyReused as e:
                raise DashError(str(e), 409) from None
            except StoreError:
                raise DashError("Axon could not save this message, so it was not sent. Check that the disk is not full, then send it again.", 503) from None
            finally:
                if run and not new:
                    self.turn_active = False
            return self._begin(row, line, display, steer, typed) if new else RuntimeCore.repeat(row)

    def send_waiting(self, input_id: str, client: str = "") -> dict[str, Any]:
        """The person sends on a message that a crash left behind."""
        import json
        with self.lock:
            run = not self.busy
            try:
                row = None if input_id in self.queued_inputs() else self._store("input_state", {"state": S.INPUT_QUEUED}, lambda ev: self.core.store.claim_input(
                    self.session_id, input_id, boot=self.core.boot_id, client=client, run=run, event=ev))
            except StoreError:
                raise DashError("Axon could not read this message, so it was not sent. Try again.", 503) from None
            if row is None:
                raise DashError("This message was already sent or removed.", 409)
            typed = json.loads(row["typed"])
            return self._begin(row, row["text"], typed.pop("display", None), bool(row["steer"]), typed)

    def _begin(self, row: dict[str, Any], line: str, display: str | None, steer: bool, typed: dict[str, Any]) -> dict[str, Any]:
        """Run a stored message, or queue it (``self.lock`` is held: whether a turn runs does not change meanwhile)."""
        agent = self.agent
        if row["run_id"] is None:
            from axon.agent.loop import STEER_STATE_TEXT
            from axon.ui.in_flight import push_queued
            with from_client():                               # every send that comes here is from the page or a phone
                item = push_queued(agent.message_queue, line, steer=steer, stored=True)     # the runtime store keeps it
            if typed.get("origin") == "user":
                item.typed_text = typed.get("typed_text")     # read when the queue is drained after the turn
            try:
                item.shown = True     # the page shows it as soon as it is queued: delivery does not repeat it
            except Exception:
                pass
            self._queued[getattr(item, "id", 0)] = row["id"]
            state = agent.steer_state() if steer and callable(getattr(agent, "steer_state", None)) else ""
            self.hub.emit("queued", {"id": getattr(item, "id", 0), "text": (display or line)[:2000], "steer": steer,
                                     "state": state, "state_text": STEER_STATE_TEXT.get(state, "")})
            self._sync_queue()                                # the turn may have read it already
            return self._first_answer(row, {"queued": True, "id": getattr(item, "id", 0), "steer": steer})
        self.turn_active = True
        run = self.run_id = row["run_id"]
        answer = self._first_answer(row, {"queued": False})
        if self.external:
            from axon.ui.repl_inbox import INBOX
            if INBOX.active:         # the terminal's main loop runs it: that thread owns the screen
                req = INBOX.post(lambda ctx: self._turn_on_terminal(ctx, line, display, typed, run), cancel=lambda: self._turn_cancelled(run))
                threading.Thread(target=self._note_if_terminal_holds, args=(req,), name="axon-dash-wait", daemon=True).start()
                return answer
        threading.Thread(target=self._turn_loop, args=(line, display, typed, run), name="axon-dash-turn", daemon=True).start()
        return answer

    def _first_answer(self, row: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        with contextlib.suppress(StoreError):              # a repeat is then answered from the row itself
            self.core.store.set_result(row["id"], {**answer, "session": self.session_id})
        return answer

    WAIT_NOTE_S = 2.0

    def _note_if_terminal_holds(self, req: Any) -> None:
        """The terminal runs page messages from its prompt; while a menu or question is open there, say why nothing happens."""
        if req.started.wait(self.WAIT_NOTE_S) or req.done.is_set():
            return
        self.hub.emit("note", {"message": "Waiting for the terminal: a menu or question is open there. "
                                          "Finish it or press Esc in the terminal and this message runs."})

    def _turn_cancelled(self, run: str | None = None) -> None:
        self._end_run(run, S.CANCELLED)
        self.run_id = None
        self.turn_active = False

    def _turn_on_terminal(self, ctx: Any, line: str, display: str | None, typed: dict[str, Any] | None = None, run: str | None = None) -> None:
        """A turn sent from the page, shown in the terminal like a typed one. The page still answers its approvals."""
        if run in self._stopped:
            self._turn_cancelled(run)
            return
        agent = self.agent
        prev_approval = agent.on_approval

        def approve(*args: Any, **kwargs: Any) -> Any:
            print("\n  Waiting for your answer in the web page (Esc here stops the turn).\n", flush=True)
            return self.approver(*args, **kwargs)

        agent.on_approval = approve
        self._next_display, self._next_run = display, (run, line)
        self._move(run, S.STARTING)
        print("\n  From the web page:", flush=True)
        try:
            ctx.run_turn(line, **(typed or {}))
        finally:
            agent.on_approval = prev_approval
            self._drop_run(run)
            self.turn_active = False

    def _drop_run(self, run: str | None) -> None:
        """A run whose turn never began (what was to run it failed first) does not stay open."""
        ready, self._next_run = self._next_run, None
        if ready is not None and run is not None and ready[0] == run:
            self._end_run(run, S.CANCELLED if run in self._stopped else S.FAILED, error="The turn could not be started.")
        if self.run_id == run:
            self.run_id = None

    def wake(self) -> None:
        """A subagent's message waits: start a turn that reads it, as soon as nothing else runs here. Runs on the
        caller's own thread. A running turn may read the message first; then there is nothing left to do."""
        with self.lock:
            if self._waking:
                return
            self._waking = True
        while True:
            with self.lock:
                if not self.attached or not self.agent.message_queue.has_agent_items():
                    self._waking = False
                    return
                if not self.busy:
                    self._waking, self.turn_active = False, True
                    break
            time.sleep(0.1)
        self._turn_loop(None, None)

    def _next_queued(self) -> tuple[str | None, str | None, dict[str, Any]]:
        """(text, what the page shows, what of it was typed: run_turn's arguments) of the next queued turn, or no text."""
        if self.external:                              # the REPL drains its own queue
            return None, None, {}
        from axon.agent.state import agents_heard, queued_turn_text
        items = self.agent.message_queue.pop_turn()
        if not items or not items[0].text.strip():
            return None, None, {}
        self._taking = {it.id: i for it in items if (i := self._queued.pop(it.id, None))}
        self.run_id = self._new_run("agent" if items[0].origin == "agent" else "queue", list(self._taking.values()))
        self.agent.message_queue.turn_due = True
        if items[0].plain:
            self.agent._model_written_prompt = True
        words = getattr(items[0], "typed_text", None)
        said = {"typed_text": words, "origin": "user"} if words else {}
        return queued_turn_text(self.agent, items), agents_heard(items) if items[0].origin in ("agent", "system") else None, said

    def _hold_unrecorded(self) -> bool:
        """A queued message that its turn never wrote down waits again, and no further one is sent by itself."""
        hold = getattr(getattr(self.agent, "message_queue", None), "hold_unrecorded", None)
        back = hold() if hold else []
        for item in back:
            if iid := self._taking.get(item.id):
                self._queued[item.id] = iid
        if back:
            self.hub.emit("note", {"message": "Your queued message was not sent and is still waiting."})
            self.hub.emit("idle", {"queue": len(self.agent.message_queue)})
        return bool(back)

    def _turn_loop(self, line: str | None, display: str | None, typed: dict[str, Any] | None = None, run: str | None = None) -> None:
        """Run *line* (nothing for a wake), then what is queued."""
        from axon.agent.loop import TurnBusyError
        agent = self.agent
        swapped = False
        prev_approval = agent.on_approval
        if self.external or prev_approval is None or prev_approval != self.approver:
            agent.on_approval = self.approver          # the page answers for turns it started
            swapped = True
        self._move(run, S.STARTING)
        if not self._started:
            self._started = True
            try:
                agent.start_session("startup")
            except Exception:
                pass
        ended = False

        def end_turns() -> None:
            nonlocal ended
            if swapped and not ended:
                agent.on_approval = prev_approval
            if not ended:
                self.turn_active = False
            ended = True

        try:
            text, shown, said = line, display, dict(typed or {})
            while True:
                if text is None:
                    with self.lock:                    # a message sent now is either seen here or starts its own turn
                        text, shown, said = self._next_queued()
                        if text is None:
                            end_turns()
                            break
                        run = self.run_id
                if run is not None and run in self._stopped:       # Stop was pressed before it began: the message waits again
                    self._end_run(run, S.CANCELLED, "interrupted", {"message": "Stopped."})
                    self.hub.emit("idle", {"queue": len(agent.message_queue)})
                    text = run = self.run_id = None
                    if self._hold_unrecorded():
                        end_turns()
                        break
                    continue
                self._next_display, self._next_run = shown, (run, text)
                try:
                    res = agent.run_turn_threaded(text, **said)
                except KeyboardInterrupt:
                    pass                                   # the wrapper already announced it
                except TurnBusyError:                      # nothing was run: the same text again once it is free
                    while getattr(agent, "busy", False):
                        time.sleep(0.05)
                    continue
                except Exception as exc:                   # a turn that crashed must say so, or the page just stops
                    self.hub.emit("error", {"message": f"The turn stopped because of an error: {type(exc).__name__}: {str(exc)[:500]}"})
                else:
                    if res is None:
                        agent.message_queue.turn_due = False
                        self.hub.emit("note", {"message": "The turn moved to the background."})
                        while getattr(agent, "busy", False):       # what is queued waits for it
                            time.sleep(0.1)
                self._drop_run(run)
                text = run = None
                if self._hold_unrecorded():
                    end_turns()
                    break
        finally:
            self._drop_run(run)
            end_turns()

    def cancel(self) -> bool:
        """Interrupt the running turn (or the slash command that is running a turn). What waits for an answer is settled as
        cancelled, and every client is told. A turn that has not begun yet does not begin."""
        run = self.run_id
        if run is not None and run not in self._stopped:
            self._stopped.add(run)
            self._move(run, S.CANCELLING)
        self._refuse_waiting()
        agent = self.agent
        if getattr(agent, "busy", False):
            try:
                return bool(agent.cancel_current_turn())
            except Exception:
                return False
        job = self.cmd_job
        if job is not None and not job.done.is_set():
            runner = getattr(self, "runner", None)
            if runner is not None:
                return runner.abort(self, job, "Stopped.")
            return job.finish({"ok": False, "html": "", "message": "Stopped.", "line": job.line})
        return run is not None and self.turn_active

    def close(self, wait: float = 0.0) -> None:
        """Stop what runs and let go of the agent. *wait*: how long the turn may take to end and save what it has."""
        if self.run_id is None or self.run_id not in self._stopped:       # a second interrupt would cut the saving short
            self.cancel()
        end = time.monotonic() + wait
        while self.busy and time.monotonic() < end:
            time.sleep(0.02)
        if self._notify_fn is not None:
            try:
                from axon.features import notify
                notify.remove_listener(self._notify_fn)
            except Exception:
                pass
        if self._log is not None:
            self._log.flush()
        self.detach()
        self.hub.close()
        self.core.detach(self)
        if self._started and not self.external:
            try:
                self.agent.end_session("exit")
            except Exception:
                pass
        if self._close:
            self._close()


IDLE_KEPT = 12                        # chats that keep their agent although nobody looks at them
IDLE_S = 1800.0


def evict_idle(srv: Any, keep: int = IDLE_KEPT, idle_s: float = IDLE_S) -> list[str]:
    """Close the agents of the chats that were idle longest. Such a chat opens again from its transcript; what lasts only
    for a session (its "always this session" answers, a mode or model chosen for it) starts over, so the newest *keep* stay."""
    now, idle = time.monotonic(), []
    with srv.lock:
        for key, rt in srv.rts.items():
            if rt is srv.default_rt or rt.busy or rt.pending or rt.hub.readers or now - rt.hub.last < idle_s \
                    or len(getattr(rt.agent, "message_queue", None) or []) or _works_behind(rt.agent):
                continue
            idle.append((rt.hub.last, key))
        gone = [(key, srv.rts.pop(key)) for _, key in sorted(idle, reverse=True)[keep:]]
    for _, rt in gone:
        rt.close()
    return [key for key, _ in gone]


def _works_behind(agent: Any) -> bool:
    """Does something of this chat still run although no turn does?"""
    try:
        return any(t.status in ("running", "queued") for t in agent.subagents.all_tasks())
    except Exception:
        return False


ARG_CAP = 20000      # what a waiting request keeps of these arguments; the page says when there is more, dash_phone_rules refuses
_WHOLE_ARGS = ("plan", "command", "patch", "diff", "content", "old_string", "new_string", "new_source")


def _small_args(args: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in (args or {}).items():
        out[str(k)] = v if isinstance(v, (int, float, bool)) or v is None else str(v)[:(ARG_CAP if k in _WHOLE_ARGS else 600)]
    return out


# ─── slash commands ─────────────────────────────────────────────────────────

# Commands that end the process or can only work with a real terminal. Everything else runs in the page.
TERMINAL_ONLY: dict[str, str] = {
    "exit": "Ends the terminal session. Close the terminal (or press Ctrl+C there); the page keeps running.",
    "quit": "Ends the terminal session. Close the terminal (or press Ctrl+C there); the page keeps running.",
    "paste": "Not needed here: paste straight into the message box (Ctrl+V or Cmd+V). /paste is for the terminal prompt.",
    "compare": "In the app, use Chat options > Compare models: the answers show side by side, with time, tokens and cost for each.",
    "phone": "In the app, use More (top right) > Open on your phone, in the browser on this computer.",
    "terminal-setup": "This sets up key bindings for the terminal prompt, so it only applies in a terminal. The page needs no setup.",
}
# Commands that run here but only change the terminal prompt: the answer says so after the output.
TERMINAL_NOTES: dict[str, str] = {
    "fullscreen": "This changes the terminal only; this page stays as it is.",
    "vim": "This changes the terminal prompt only; the message box in the page is not affected.",
    "statusline": "This is the terminal's status line; the page shows its own status bar.",
    "statusbar": "This is the terminal's status bar; the page shows its own status bar.",
    "color": "This colours the terminal prompt only.",
    "keybindings": "These are the terminal's shortcuts; the page has its own (press ? for them).",
}


class _PageOut(io.StringIO):
    """Captured command output. It reports UTF-8 (a bare StringIO reports none, so the terminal screens fell back to
    ASCII and drew '?' for every dot and '|' for bars)."""
    encoding = "utf-8"


class _ByThread:
    """Stands in for sys.stdout, stderr or stdin while a command runs: the command's thread gets the command's own stream,
    every other thread of the server the real one."""

    def __init__(self, real: Any, own: Any) -> None:
        self._real, self._own, self._thread = real, own, threading.current_thread()

    def _stream(self) -> Any:
        return self._own if threading.current_thread() is self._thread else self._real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream(), name)

    def __iter__(self) -> Any:
        return iter(self._stream())


_RUN_LOCK = threading.Lock()


@contextlib.contextmanager
def _empty_stdin() -> Any:
    """stdin at end-of-file: a command that asks a question gets EOF instead of blocking the server."""
    old = sys.stdin
    sys.stdin = io.StringIO("")
    try:
        yield
    finally:
        sys.stdin = old


class CommandJob:
    def __init__(self, line: str) -> None:
        self.id = secrets.token_hex(6)
        self.line = line
        self.started = time.time()
        self.done = threading.Event()
        self.result: dict[str, Any] = {}
        self.thread: threading.Thread | None = None
        self._gate = threading.Lock()
        self._holds_lock = False
        self._restore: Callable[[], None] | None = None

    def finish(self, result: dict[str, Any]) -> bool:
        """Publish the answer once. Whoever gets here first (the command, the timeout, Stop) wins; the command
        lock is freed here, so no path can leave it held."""
        with self._gate:
            if self.done.is_set():
                return False
            self.result = result
            if self._restore is not None:
                self._restore()
                self._restore = None
            if self._holds_lock:
                self._holds_lock = False
                _RUN_LOCK.release()
            self.done.set()
            return True


_GIT_COMMANDS = ("diff", "git", "commit", "pr")
_USAGE_RE = re.compile(r"^\s*Usage:\s*(.+)", re.S)
COMMAND_TIMEOUT_S = 300


class CommandRunner:
    """Runs slash commands with stdout/stderr captured (and stdin empty, so a picker that wants a terminal
    gets end-of-file instead of hanging the server).

    A command that starts a model turn does not run it here: the turn is taken from the command and started as an
    ordinary chat turn, so it streams in Chat, can be stopped there, and never holds the command lock."""

    def __init__(self, srv: Any = None) -> None:
        self.jobs: dict[str, CommandJob] = {}
        self.srv = srv
        self.timeout = COMMAND_TIMEOUT_S

    def list_commands(self, runtime: Runtime | None) -> list[dict[str, Any]]:
        from axon.commands.registry import list_command_names, visible_commands
        out = []
        seen = set()
        for c in sorted(visible_commands(), key=lambda c: c.name):
            seen.add(c.name)
            term = TERMINAL_ONLY.get(c.name)
            out.append({"name": f"/{c.name}", "aliases": [f"/{a}" for a in c.aliases], "category": c.category,
                        "description": c.description, "usage": c.usage, "kind": "builtin",
                        "terminal_only": term or ""})
        try:
            ws = runtime.workspace if runtime else None
            for name, desc in list_command_names(ws, runtime.agent if runtime else None):
                if name.lstrip("/") not in seen:
                    out.append({"name": name, "aliases": [], "category": "Custom and skills", "description": desc,
                                "usage": name, "kind": "extension", "terminal_only": ""})
        except Exception:
            pass
        return out

    # ── helpers ──
    def _hide_token(self, text: str) -> str:
        links = list(getattr(getattr(self.srv, "signins", None), "links", ()))
        for tok in [*links, getattr(getattr(self.srv, "phone", None), "_token", "")]:
            if tok:
                text = text.replace(tok, "[hidden]")
        return re.sub(r"([?&]t=)[A-Za-z0-9_\-]{12,}", r"\1[hidden]", text)

    @staticmethod
    def _quick(job: CommandJob, result: dict[str, Any]) -> CommandJob:
        job.finish({"html": "", "ms": 0, "line": job.line, **result})
        return job

    def _in_git_repo(self, ws: Path) -> bool:
        try:
            from axon.features.gitops import git_available, repo_root
            return bool(git_available() and repo_root(ws) is not None)
        except Exception:
            return True

    def _switched(self, rt: Runtime, before: str, line: str) -> dict[str, Any]:
        """The command left the runtime on another session (/clear, /new, /branch, /resume). The server finds the
        runtime by its current session id as well as its first one, so the page's event stream follows."""
        after = rt.session_id
        if not after or after == before:
            return {}
        return {"from": before, "to": after}

    def start(self, rt: Runtime, line: str, cards: bool = False) -> CommandJob:
        line = line.strip()
        if not line.startswith(("/", "#")):
            raise DashError("a slash command starts with /")
        name = (line[1:].split(None, 1) or [""])[0].lower() if line.startswith("/") else ""
        from axon.commands.registry import resolve_builtin
        cmd = resolve_builtin(name) if name else None
        key = cmd.name if cmd else name
        job = CommandJob(line)
        self.jobs[job.id] = job
        while len(self.jobs) > 40:
            self.jobs.pop(next(iter(self.jobs)))
        rest = line.split(None, 1)[1].strip() if len(line.split(None, 1)) > 1 else ""
        if key in TERMINAL_ONLY:
            return self._quick(job, {"ok": False, "message": TERMINAL_ONLY[key], "terminal_only": True})
        from axon.features import dash_cmdcards                # a structured card (or a confirm card) instead of terminal text
        card = dash_cmdcards.try_card(self.srv, rt, line) if cards and self.srv is not None else None
        if card is not None:
            return self._quick(job, {"ok": True, "card": card})
        # Yes was already answered in the card: the command's own "are you sure? [y/N]" has no keyboard here and would say No
        card_said_yes = bool(cards and self.srv is not None and dash_cmdcards.needs_confirm(line))
        if key in ("provider", "providers") or (key == "model" and not rest):
            return self._quick(job, {"ok": True, "open": "#/settings/providers",
                                     "message": f"{('/' + key)} opens Settings, Model and keys: that is where you choose a provider and model."})
        if key in ("resume", "delete") and not rest:
            # In the terminal these open a picker. Here that picker is the Sessions page; with no keyboard to answer a
            # prompt the command would otherwise take its default (resume the newest session / delete nothing).
            verb = "open" if key == "resume" else "delete"
            return self._quick(job, {"ok": True, "open": "#/sessions",
                                     "message": f"Choose the session to {verb} in Sessions. You can also give its id: /{key} <id>."})
        if key == "setup":
            return self._quick(job, {"ok": True, "open": "#/settings/providers",
                                     "message": "Setup is a terminal wizard. In the page, Settings, Model and keys does the same: choose a provider, add its key and pick a model."})
        if key in ("open", "dash", "web"):
            # This page IS the app: starting another server (on the default port, with a fresh link) is never wanted.
            port = getattr(self.srv, "port", 0)
            local = f"http://127.0.0.1:{port}" if port else ""
            if rest.split()[:1] == ["stop"]:
                return self._quick(job, {"ok": False, "message": "This page is the app itself, so it can't be stopped from here. Close it from the terminal that started it."})
            if rest.split()[:1] == ["signout"]:
                return self._quick(job, {"ok": False, "message": "Use Sign out everywhere in the command palette (Ctrl/Cmd+K). In a terminal, /open signout does it."})
            return self._quick(job, {"ok": True, "message": "Axon is already open: you are looking at it." + (f" Its local address is {local}." if local else ""),
                                     "copy": local})
        if key in _GIT_COMMANDS and not (key == "diff" and re.match(r"T\d", rest)) and not self._in_git_repo(rt.workspace):
            return self._quick(job, {"ok": False, "message": "This folder isn't a git repository.",
                                     "action": {"label": "Start tracking changes here (git init)", "shell": "git init"}})

        def work() -> None:
            t0 = time.time()
            buf = _PageOut()
            ok, message, exit_req = True, "", False
            captured: list[tuple[str, dict[str, Any]]] = []       # prompts the command wanted to run, and what of them was typed
            if not _RUN_LOCK.acquire(timeout=5):
                job.finish({"ok": False, "html": "", "message": "Another command is still running. Wait for it to finish, or press Stop.", "ms": 0})
                return
            job._holds_lock = True
            saved = (sys.stdout, sys.stderr, sys.stdin)
            old_cols = os.environ.get("COLUMNS")
            agent = rt.agent
            had_own = "run_turn" in getattr(agent, "__dict__", {})
            orig_turn = agent.__dict__.get("run_turn") if had_own else None
            me = threading.current_thread()

            def capture(user_input: str, *a: Any, **k: Any) -> Any:
                if threading.current_thread() is me:
                    captured.append((user_input, k))
                    return None
                return (orig_turn or type(agent).run_turn.__get__(agent))(user_input, *a, **k)

            def restore() -> None:
                sys.stdout, sys.stderr, sys.stdin = saved
                if old_cols is None:
                    os.environ.pop("COLUMNS", None)
                else:
                    os.environ["COLUMNS"] = old_cols
                if agent.__dict__.get("run_turn") is capture:
                    if had_own:
                        agent.run_turn = orig_turn
                    else:
                        agent.__dict__.pop("run_turn", None)

            job._restore = restore
            before = rt.session_id
            os.environ["COLUMNS"] = "110"
            agent.run_turn = capture
            sys.stdout, sys.stderr, sys.stdin = _ByThread(saved[0], buf), _ByThread(saved[1], buf), _ByThread(saved[2], io.StringIO(""))
            try:
                from axon.commands.registry import dispatch_command
                try:
                    with from_client():                      # /q, /loop: what it queues never becomes a terminal command
                        if card_said_yes:
                            from axon.ui.menus import confirmed_by_the_user
                            with confirmed_by_the_user():
                                res = dispatch_command(line, agent)
                        else:
                            res = dispatch_command(line, agent)
                except KeyboardInterrupt:
                    res, message = None, "Stopped."
                    ok = False
                except SystemExit:
                    res, message, ok = None, "This command tried to end the process, so it was blocked.", False
                if res is not None:
                    ok = bool(getattr(res, "success", True))
                    message = str(getattr(res, "message", "") or "")
                    exit_req = bool(getattr(res, "should_exit", False))
                elif not message:
                    message = "Not a command: type it in the chat to send it to the model." if not buf.getvalue() else ""
                if exit_req:
                    message = "This command ends the session. Use the terminal for that; the page stays open."
            except BaseException as e:  # noqa: BLE001 - the page must get an answer
                ok, message = False, f"{type(e).__name__}: {e}"
            if job.done.is_set():
                return                                     # timed out or stopped meanwhile: the answer is already out
            text = self._hide_token(buf.getvalue())
            shown, total = _cap(text, 400_000)
            plain = strip_ansi(text).strip()
            result: dict[str, Any] = {"ok": ok, "html": ansi_to_html(shown), "plain_len": len(plain), "message": message,
                                      "truncated": total > 400_000, "ms": int((time.time() - t0) * 1000), "line": line}
            m = _USAGE_RE.match(plain)
            if m and not captured and len(plain) < 1500:
                result.update(html="", needs_arg=m.group(1).strip().splitlines()[0][:300],
                              message=message if message and not message.startswith("Usage") else "")
            if key in TERMINAL_NOTES and not result.get("message"):
                result["message"] = TERMINAL_NOTES[key]
            sw = self._switched(rt, before, line)
            if sw:
                result["switched"] = sw
                if cmd is not None and cmd.name in ("branch", "fork"):
                    result["message"] = (f"Branched: you are now in a new session ({sw['to'][:8]}). "
                                         f"To go back, open the earlier one: /resume {sw['from']}")
                elif cmd is not None and cmd.name in ("clear", "reset", "new"):
                    result["message"] = f"Started a fresh session. The previous one is still in Sessions: /resume {sw['from']}"
                else:
                    result["message"] = result["message"] or f"Now in session {sw['to'][:8]}. The previous one was {sw['from']}."
            if captured:
                result.update(chat=True, session=rt.session_id)
                ready, why = (True, "")
                if self.srv is not None:
                    from axon.features import dash_providers as dp
                    ready, why = dp.provider_ready(self.srv, rt)
                if not ready:
                    result.update(ok=False, chat=False, message=why)
                    captured.clear()
                else:
                    result["message"] = "Started in Chat: the answer streams there."
            if not job.finish(result):
                return
            if rt.cmd_thread is me:
                rt.cmd_thread = None
            if captured:
                try:
                    rt.send(captured[0][0], display=line, typed=captured[0][1])
                    for extra, typed in captured[1:]:
                        rt.send(extra, steer=False, typed=typed)
                except Exception as e:  # noqa: BLE001
                    rt.hub.emit("error", {"message": f"{type(e).__name__}: {e}"})

        def watchdog() -> None:
            if job.done.wait(self.timeout):
                return
            self.abort(rt, job, f"This command ran too long (over {int(self.timeout)} s) and was stopped.")

        job.thread = rt.cmd_thread = threading.Thread(target=work, name="axon-dash-cmd", daemon=True)
        rt.cmd_job = job
        rt.runner = self
        rt.cmd_thread.start()
        threading.Thread(target=watchdog, name="axon-dash-cmd-watch", daemon=True).start()
        return job

    def abort(self, rt: Runtime, job: CommandJob, why: str = "Stopped.") -> bool:
        """End a command now: answer the page, free the lock, and interrupt the thread as far as Python allows."""
        t = job.thread
        won = job.finish({"ok": False, "html": "", "message": why, "ms": int((time.time() - job.started) * 1000), "line": job.line})
        if won and t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(t.ident or 0), ctypes.py_object(KeyboardInterrupt))
            except Exception:
                pass
        if rt.cmd_thread is t:
            rt.cmd_thread = None
        return won


# ─── shell ──────────────────────────────────────────────────────────────────

class ShellJob:
    def __init__(self, command: str, cwd: Path) -> None:
        self.id = secrets.token_hex(5)
        self.command = command
        self.cwd = str(cwd)
        self.started = time.time()
        self.hub = EventHub(cap=20000, max_bytes=SHELL_RING_BYTES, reader_bytes=SHELL_RING_BYTES)
        self.proc: subprocess.Popen[bytes] | None = None
        self.code: int | None = None
        self.refused = ""
        self.finished = 0.0
        self.killed = False
        self.end_cwd = ""
        self.bytes = 0
        self.text: list[str] = []
        self.text_len = 0
        self.on_done: Callable[["ShellJob"], None] | None = None

    def done(self) -> None:
        if self.on_done is not None:
            try:
                self.on_done(self)
            except Exception:
                pass

    def summary(self) -> dict[str, Any]:
        return {"id": self.id, "command": self.command, "cwd": self.cwd, "started": self.started, "code": self.code,
                "running": self.proc is not None and self.code is None and not self.refused, "refused": self.refused,
                "duration": round((self.finished or time.time()) - self.started, 2), "killed": self.killed}


class ShellRunner:
    """Line-based command runner for the Shell panel (stdout and stderr streamed separately; no PTY, so
    full-screen programs such as vim or top do not work)."""
    MAX_BYTES = 8 * 1024 * 1024

    def __init__(self) -> None:
        self.jobs: dict[str, ShellJob] = {}
        self.history: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.cwds: dict[str, Path] = {}   # project folder -> where its last command ended

    def current_cwd(self, ws: Path) -> Path:
        """The folder the next command starts in, so `cd` carries over as it does in a terminal."""
        cwd = self.cwds.get(str(ws))
        return cwd if cwd is not None and cwd.is_dir() else Path(ws)

    def _note_cwd(self, job: ShellJob, ws: Path, cwd_file: str, command: str) -> None:
        """Remember where the command ended. A shell without an exit trap only follows a lone `cd <path>`."""
        ended = ""
        if cwd_file:
            try:
                ended = Path(cwd_file).read_text(encoding="utf-8", errors="surrogateescape").strip()
            except OSError:
                pass
            try:
                os.unlink(cwd_file)
            except OSError:
                pass
        elif job.code == 0:
            m = re.fullmatch(r"\s*cd\s+(?:/d\s+)?[\"']?([^\"'&|;]+?)[\"']?\s*", command, re.IGNORECASE)
            if m:
                ended = str((Path(job.cwd) / os.path.expanduser(m.group(1))).resolve())
        if ended and Path(ended).is_dir():
            self.cwds[str(ws)] = Path(ended)
            job.end_cwd = ended

    def guard(self, command: str, ws: Path, cwd: Path | None = None) -> str:
        from axon.permissions.engine import catastrophic_command, shell_credential_access
        if not command.strip():
            return "empty command"
        why = catastrophic_command(command)
        if why:
            return f"refused (destructive): {why}"
        # Checked as if typed after a cd, so relative paths and recursive reads resolve from the real folder.
        here = f"cd {shlex.quote(str(cwd))} && " if cwd is not None and Path(cwd) != Path(ws) else ""
        why = shell_credential_access(here + command, ws)
        if why:
            return f"refused (credential access): {why}"
        return ""

    def start(self, command: str, cwd: Path, ws: Path, settings: Any, on_done: Callable[[ShellJob], None] | None = None) -> ShellJob:
        from axon.platform import kill_process_tree, new_process_group_kwargs, shell_command_argv, shell_info  # noqa: F401
        from axon.permissions import sandbox
        from axon.tools.shell import _child_env
        job = ShellJob(command, cwd)
        job.on_done = on_done
        with self.lock:
            self.jobs[job.id] = job
            while len(self.jobs) > 30:
                old = next(iter(self.jobs))
                if self.jobs[old].proc is not None and self.jobs[old].code is None:
                    break
                self.jobs.pop(old)
        why = self.guard(command, ws, cwd)
        if why:
            job.refused = why
            job.finished = time.time()
            job.hub.emit("refused", {"message": why})
            job.hub.emit("exit", {"code": None, "refused": True})
            job.hub.close()
            self._remember(job)
            job.done()
            return job
        info = shell_info()
        env = _child_env(ws)
        cwd_file = ""
        script = command
        if info.kind in ("bash", "sh", "zsh") and not info.is_powershell:
            fd, cwd_file = tempfile.mkstemp(prefix="axon-cwd-")
            os.close(fd)
            env["AXON_CWD_FILE"] = cwd_file
            script = "trap 'pwd -P > \"$AXON_CWD_FILE\"' EXIT\n" + command
        argv = shell_command_argv(script, info)
        try:
            if sandbox.enabled(settings):
                if isinstance(argv, list):
                    argv = sandbox.wrap_argv(argv, settings)
        except Exception as e:
            job.refused = f"the sandbox is on but could not wrap the command: {e}"
            job.finished = time.time()
            job.hub.emit("refused", {"message": job.refused})
            job.hub.emit("exit", {"code": None, "refused": True})
            job.hub.close()
            self._remember(job)
            job.done()
            return job
        try:
            proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, **new_process_group_kwargs())
        except OSError as e:
            job.refused = f"could not start the shell: {e.strerror or e}"
            job.finished = time.time()
            job.hub.emit("refused", {"message": job.refused})
            job.hub.emit("exit", {"code": None, "refused": True})
            job.hub.close()
            self._remember(job)
            job.done()
            return job
        job.proc = proc
        job.hub.emit("start", {"command": command, "cwd": str(cwd), "pid": proc.pid,
                               "sandbox": bool(sandbox.enabled(settings))})

        def pump(stream: Any, name: str) -> None:
            import codecs
            dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            try:
                for chunk in iter(lambda: stream.read1(32768), b""):
                    job.bytes += len(chunk)
                    if job.bytes > self.MAX_BYTES:
                        job.hub.emit("note", {"message": "Output limit reached; the command was stopped."})
                        kill_process_tree(proc)
                        return
                    piece = dec.decode(chunk)
                    if job.text_len < 8_000_000:
                        job.text.append(strip_ansi(piece))
                        job.text_len += len(piece)
                    job.hub.emit("out", {"stream": name, "html": ansi_to_html(piece)})
            except (OSError, ValueError):
                pass

        readers = [threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True)]
        for r in readers:
            r.start()

        def reap() -> None:
            code = proc.wait()
            for r in readers:
                r.join(timeout=2)
            job.code = code
            job.finished = time.time()
            self._note_cwd(job, ws, cwd_file, command)
            job.hub.emit("exit", {"code": code, "duration": round(job.finished - job.started, 2), "killed": job.killed,
                                  "cwd": str(self.current_cwd(ws))})
            job.hub.close()
            self._remember(job)
            job.done()

        threading.Thread(target=reap, daemon=True).start()
        return job

    def _remember(self, job: ShellJob) -> None:
        self.history.append(job.summary())
        del self.history[:-100]

    def kill(self, job_id: str) -> bool:
        from axon.platform import kill_process_tree
        job = self.jobs.get(job_id)
        if job is None or job.proc is None or job.code is not None:
            return False
        job.killed = True
        kill_process_tree(job.proc)
        return True

    def kill_all(self) -> None:
        for j in list(self.jobs.values()):
            self.kill(j.id)


# ─── attachments ────────────────────────────────────────────────────────────

class Attachments:
    """Stores what the user drops or pastes through the same durable places the terminal uses and returns
    the chip text that goes into the prompt."""
    MAX_UPLOAD = 64 * 1024 * 1024

    def __init__(self) -> None:
        self.pastes: dict[str, dict[str, Any]] = {}
        self.counter = 0
        self.lock = threading.Lock()

    def add_file(self, name: str, data: bytes, workspace: Path) -> dict[str, Any]:
        from axon.agent import attachments as att
        from axon.agent.images import IMAGE_EXTENSIONS, ingest_image_file
        safe = re.sub(r"[^\w.\- ]+", "_", Path(name or "file").name).strip(" .")[:80] or "file"
        from axon.features import dash_fs
        if dash_fs.is_secret_file(Path(name or "file").name):
            raise DashError(f'{Path(name or "file").name[:80]} is a credential file, so Axon does not attach it', 403)
        tmpdir = storage.cache_dir("dash-uploads")
        updir = tmpdir / secrets.token_hex(6)           # its own folder, so the file keeps its real name for the model to see
        updir.mkdir(mode=0o700, exist_ok=True)
        tmp = updir / safe
        tmp.write_bytes(data)
        try:
            os.chmod(tmp, 0o600)
            if tmp.suffix.lower() in IMAGE_EXTENSIONS:
                image = ingest_image_file(str(tmp))
                if image is None:
                    raise DashError("that image could not be read", 415)
                return {"kind": "image", "chip": image.label, "name": safe, "size": len(data),
                        "width": image.width, "height": image.height}
            try:
                a = att.ingest_file(tmp)
            except att.ProtectedFile:
                raise DashError(f'{Path(name or "file").name[:80]} is a credential or system file, so Axon does not attach it', 403) from None
            except OSError as e:
                raise DashError(f"could not save the file: {e.strerror or e}", 500) from None
            res = {"kind": "file", "chip": a.chip.replace(tmp.name, safe), "name": safe, "size": len(data),
                   "stored": a.stored_path.name}
            labels = att.secret_labels(data)
            if labels:
                res["secrets"] = labels
            return res
        finally:
            try:
                tmp.unlink()
                updir.rmdir()
            except OSError:
                pass

    def add_text(self, text: str, window: int = 200_000) -> dict[str, Any]:
        from axon.agent import large_input
        with self.lock:
            self.counter += 1
            n = self.counter
        tokens = large_input.estimate_tokens(text)
        lines = text.count("\n") + 1
        path = large_input.save_full_text(text, upload=True)
        chip = f"[Pasted text #{n}: {lines:,} lines, ~{tokens:,} tokens]"
        with self.lock:
            self.pastes[chip] = {"text": text, "path": str(path) if path else "", "lines": lines, "tokens": tokens}
            while len(self.pastes) > 20:
                self.pastes.pop(next(iter(self.pastes)))
        return {"kind": "text", "chip": chip, "lines": lines, "tokens": tokens, "chars": len(text),
                "saved": bool(path), "limit_tokens": large_input.inline_limit(window)}

    def expand(self, text: str) -> str:
        """Chips back to what the model should receive (pasted text in full; Axon's own large-input logic then
        decides whether to send it whole or as start, end and a saved path)."""
        def repl(m: re.Match[str]) -> str:
            hit = self.pastes.get(m.group(0))
            return hit["text"] if hit else m.group(0)
        out = re.sub(r"\[Pasted text #\d+: [^\]]*\]", repl, text)
        try:
            from axon.features import dash_attach
            out = dash_attach.expand(out)           # @path references and folder chips added by drag and drop
        except Exception:
            pass
        try:
            from axon.agent.attachments import expand_file_chips
            from axon.agent.images import compact_image_paths
            out, _ = compact_image_paths(expand_file_chips(out))
        except Exception:
            pass
        return out
