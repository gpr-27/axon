"""The SQLite file behind the runtime: ``AXON_HOME/run/axon.db``.

One row changes and its event is written in the same transaction, so what a client is told and what is stored never
differ. A change that the tables in :mod:`axon.runtime.states` do not allow is refused.

Any number of processes may have the file open. The numbers of a session's events are given out by the one process that
runs the session (it holds the session's lease)."""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from axon import storage
from axon.agent.state import StopSafeLock
from axon.errors import AxonError
from axon.session.crypto import plain_value, seal
from axon.runtime import states as S

BUSY_S = 10.0
SESSION_EVENT_BYTES = 8 * 1024 * 1024          # kept per session; what is older is still in web-events.jsonl
ALL_EVENT_BYTES = 128 * 1024 * 1024
EVENT_DAYS = 14
_TRIM_EVERY_BYTES = 512 * 1024

_V1 = """
CREATE TABLE boots (id TEXT PRIMARY KEY, owner TEXT NOT NULL, started REAL NOT NULL, ended REAL);
CREATE TABLE sessions (id TEXT PRIMARY KEY, workspace TEXT NOT NULL, transcript TEXT NOT NULL, last_seq INTEGER NOT NULL,
  dropped_seq INTEGER NOT NULL, updated REAL NOT NULL);
CREATE TABLE runs (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, input_id TEXT, state TEXT NOT NULL, client TEXT NOT NULL,
  boot_id TEXT NOT NULL, created REAL NOT NULL, started REAL, ended REAL, stop_reason TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '');
CREATE INDEX runs_by_session ON runs (session_id, created);
CREATE INDEX runs_by_state ON runs (state);
CREATE TABLE events (session_id TEXT NOT NULL, seq INTEGER NOT NULL, first_seq INTEGER NOT NULL, run_id TEXT, type TEXT NOT NULL,
  ts REAL NOT NULL, json TEXT NOT NULL, PRIMARY KEY (session_id, seq));
CREATE TABLE inputs (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, idempotency_key TEXT, text_hash TEXT NOT NULL, kind TEXT NOT NULL,
  text TEXT NOT NULL, shown TEXT NOT NULL, typed TEXT NOT NULL, steer INTEGER NOT NULL, state TEXT NOT NULL, client TEXT NOT NULL,
  boot_id TEXT NOT NULL, run_id TEXT, result TEXT, created REAL NOT NULL, UNIQUE (session_id, idempotency_key));
CREATE INDEX inputs_by_state ON inputs (session_id, state);
CREATE TABLE approvals (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT, kind TEXT NOT NULL, tool TEXT NOT NULL,
  payload TEXT NOT NULL, args_hash TEXT NOT NULL, state TEXT NOT NULL, choice TEXT, answer TEXT, answered_by TEXT,
  boot_id TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, answered REAL);
CREATE INDEX approvals_by_state ON approvals (state, session_id);
CREATE TABLE tool_calls (session_id TEXT NOT NULL, id TEXT NOT NULL, run_id TEXT, name TEXT NOT NULL, args_hash TEXT NOT NULL,
  state TEXT NOT NULL, boot_id TEXT NOT NULL, created REAL NOT NULL, ended REAL, PRIMARY KEY (session_id, id));
CREATE INDEX tool_calls_by_state ON tool_calls (state, session_id);
CREATE TABLE clients (id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, last_seen REAL NOT NULL);
"""
MIGRATIONS: tuple[str, ...] = (_V1,)           # number n brings the file from version n to n + 1; never change one, add one


class StoreError(AxonError, OSError):
    """The runtime store could not be opened, read or written. An OSError too, so that a server that cannot start says why."""


class NewerSchema(StoreError):
    """The file was written by a newer Axon."""


class IllegalTransition(AxonError):
    """A run cannot go from its state to the one asked for."""


class KeyReused(AxonError):
    """The idempotency key of an earlier message came with different text."""


class ArgumentsChanged(AxonError):
    """The answer was given for other arguments than the ones that wait."""


class AlreadyAnswered(AxonError):
    """The request is settled. ``row`` says how and by whom."""

    def __init__(self, row: dict[str, Any]) -> None:
        super().__init__(f"already answered: {row.get('choice')} by {row.get('answered_by')}")
        self.row = row


Event = tuple[int | None, str, dict[str, Any]]           # (number or None for the next one, type, data)


def new_id() -> str:
    return secrets.token_hex(8)


def _redact(value: Any) -> Any:
    from axon.session.activity import redact
    return redact(value)


class Store:
    """One open connection, shared by the threads of this process."""

    def __init__(self, path: Path | str = ":memory:", migrations: Sequence[str] = MIGRATIONS,
                 clean: Callable[[Any], Any] = _redact) -> None:
        self.path = path if path == ":memory:" else Path(path)
        self.clean = clean
        self._lock = StopSafeLock()                 # a stopped turn may be in here
        self._unwatched: dict[str, int] = {}        # bytes of events written per session since the last trim
        self.changed = threading.Condition()
        self.version = 0                            # goes up with every event
        try:
            if isinstance(self.path, Path):
                self._private()
            self._db: sqlite3.Connection | None = sqlite3.connect(self.path, timeout=BUSY_S, isolation_level=None, check_same_thread=False)
            self._db.row_factory = lambda cur, row: sqlite3.Row(cur, tuple(plain_value(v) for v in row))
            self._wal()
            self._migrate(migrations)
        except sqlite3.Error as e:
            self.close()
            raise StoreError(f"Axon could not open its record of running chats ({self.path}): {e}. Your chats are not in this "
                             "file; if it stays broken, move it away and Axon makes a new one.") from e
        except OSError as e:
            if isinstance(e, StoreError):
                self.close()
                raise
            raise StoreError(f"Axon could not open its record of running chats ({self.path}): {e.strerror or e}") from e

    _db: sqlite3.Connection | None = None

    def _private(self) -> None:
        """The folder is 0700 and the file 0600 before SQLite sees it; its -wal and -shm files take the file's mode."""
        assert isinstance(self.path, Path)
        storage.make_dirs(self.path.parent)
        with contextlib.suppress(FileExistsError):
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        if os.name != "nt":
            for p, mode in ((self.path.parent, 0o700), (self.path, 0o600)):
                if p.stat().st_mode & 0o077:
                    os.chmod(p, mode)

    def _wal(self) -> None:
        end = time.monotonic() + BUSY_S
        while True:                                 # changing the mode does not wait for another process that does the same
            try:
                self._db.execute("PRAGMA journal_mode=WAL").fetchone()          # type: ignore[union-attr]
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or time.monotonic() > end:
                    raise
                time.sleep(0.02)

    def _migrate(self, migrations: Sequence[str]) -> None:
        db = self._db
        assert db is not None
        db.execute("BEGIN IMMEDIATE")               # of several processes that open a new file, one makes the tables
        try:
            db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            row = db.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
            have = int(row[0]) if row else 0
            if have > len(migrations):
                raise NewerSchema(f"This Axon is older than the one that last used {self.path} (format {have}, this one knows "
                                  f"{len(migrations)}). Update Axon, or move that file away to start a new one.")
            for i in range(have, len(migrations)):
                for statement in migrations[i].split(";"):
                    if statement.strip():
                        db.execute(statement)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (str(len(migrations)),))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            if db is not None:
                db.close()

    @contextlib.contextmanager
    def tx(self, durable: bool = True) -> Iterator[sqlite3.Connection]:
        """One write transaction. Every commit survives the end of this process; a ``durable`` one is also handed to the
        disk before this returns."""
        with self._lock:
            db = self._db
            if db is None:
                raise StoreError("Axon's record of running chats is closed")
            try:
                if db.in_transaction:               # a stop landed while an earlier one was being rolled back
                    db.rollback()
                db.execute(f"PRAGMA synchronous={'FULL' if durable else 'NORMAL'}")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.execute("COMMIT")
            except BaseException as e:
                with contextlib.suppress(sqlite3.Error):
                    if db.in_transaction:
                        db.rollback()
                if isinstance(e, sqlite3.Error):
                    raise StoreError(f"Axon could not write its record of running chats: {e}") from e
                raise
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def rows(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            if self._db is None:
                raise StoreError("Axon's record of running chats is closed")
            try:
                return [dict(r) for r in self._db.execute(sql, args)]
            except sqlite3.Error as e:
                raise StoreError(f"Axon could not read its record of running chats: {e}") from e

    def row(self, sql: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        found = self.rows(sql, args)
        return found[0] if found else None

    # ── processes ──
    def add_boot(self, boot_id: str, owner: dict[str, Any]) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO boots VALUES (?, ?, ?, NULL)", (boot_id, json.dumps(owner), time.time()))

    def end_boot(self, boot_id: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE boots SET ended = ? WHERE id = ?", (time.time(), boot_id))

    # ── sessions and events ──
    def add_session(self, sid: str, workspace: str, transcript: str, seq: int = 0) -> int:
        """Register a session whose record goes up to number *seq*. Returns the last number that was given out."""
        with self.tx(durable=False) as db:
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET workspace = excluded.workspace, "
                       "transcript = excluded.transcript, updated = excluded.updated, last_seq = max(last_seq, excluded.last_seq), "
                       # numbers this file never saw (an older Axon wrote them) can only be read from the record
                       "dropped_seq = CASE WHEN excluded.last_seq > last_seq THEN excluded.last_seq ELSE dropped_seq END",
                       (sid, workspace, transcript, seq, seq, time.time()))
            return int(db.execute("SELECT last_seq FROM sessions WHERE id = ?", (sid,)).fetchone()[0])

    def _event(self, db: sqlite3.Connection, sid: str, event: Event | None, run_id: str | None, first: int | None = None,
               clean: bool = True) -> None:
        if event is None:
            return
        seq, kind, data = event
        db.execute("INSERT OR IGNORE INTO sessions VALUES (?, '', '', 0, 0, ?)", (sid, time.time()))
        if seq is None:
            seq = int(db.execute("SELECT last_seq FROM sessions WHERE id = ?", (sid,)).fetchone()[0]) + 1
        body = {k: v for k, v in data.items() if k not in ("type", "ts", "seq")}
        text = json.dumps(self.clean(body) if clean else body, ensure_ascii=False, default=str)
        db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                   (sid, seq, first or seq, run_id, kind, float(data.get("ts") or time.time()), seal(text)))
        db.execute("UPDATE sessions SET last_seq = max(last_seq, ?), updated = ? WHERE id = ?", (seq, time.time(), sid))
        size = self._unwatched[sid] = self._unwatched.get(sid, 0) + len(text)
        if size >= _TRIM_EVERY_BYTES:
            self._unwatched[sid] = 0
            self._trim(db, sid, SESSION_EVENT_BYTES)

    def add_event(self, sid: str, event: Event, run_id: str | None = None, first: int | None = None, clean: bool = True) -> None:
        """An event that changes no state. A number that is already there keeps what it has."""
        with self.tx(durable=False) as db:
            self._event(db, sid, event, run_id, first, clean)

    @staticmethod
    def _trim(db: sqlite3.Connection, sid: str, keep_bytes: int) -> None:
        cut = db.execute("SELECT max(seq) FROM (SELECT seq, sum(length(json)) OVER (ORDER BY seq DESC) AS size FROM events "
                         "WHERE session_id = ?) WHERE size > ?", (sid, keep_bytes)).fetchone()[0]
        if cut is not None:
            db.execute("DELETE FROM events WHERE session_id = ? AND seq <= ?", (sid, cut))
            db.execute("UPDATE sessions SET dropped_seq = max(dropped_seq, ?) WHERE id = ?", (cut, sid))

    def events(self, sid: str, after: int = 0, limit: int = 1000, max_bytes: int = 1_000_000) -> tuple[list[dict[str, Any]], bool]:
        """(events after number *after*, gap). With a gap some of them are gone, or *after* lies inside a burst of text that
        is stored as one event: only a snapshot is exact then."""
        s = self.row("SELECT last_seq, dropped_seq FROM sessions WHERE id = ?", (sid,))
        if s is None:
            return [], after > 0
        if after > s["last_seq"] or after < s["dropped_seq"] or self.row(
                "SELECT 1 FROM events WHERE session_id = ? AND seq > ? AND first_seq <= ? LIMIT 1", (sid, after, after)):
            return [], True
        out, used = [], 0
        for r in self.rows("SELECT seq, run_id, type, ts, json FROM events WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                           (sid, after, limit)):
            if r["json"].startswith("ENC:"):
                return [], True                     # written under another passphrase: a snapshot is exact
            used += len(r["json"])
            if out and used > max_bytes:
                break
            out.append({"seq": r["seq"], "run": r["run_id"], "type": r["type"], "ts": r["ts"], "data": json.loads(r["json"])})
        return out, False

    def forget(self, sid: str) -> None:
        """The session was deleted: nothing it said stays here."""
        with self.tx() as db:
            for table in ("events", "inputs", "approvals", "tool_calls", "runs"):
                db.execute(f"DELETE FROM {table} WHERE session_id = ?", (sid,))
            db.execute("DELETE FROM sessions WHERE id = ?", (sid,))

    def tidy(self) -> None:
        """At start: drop events that are too old or too many, and everything of sessions whose folder is gone."""
        # a new chat has no folder until its first message, so only sessions that have been quiet for a day count
        for s in self.rows("SELECT id, transcript FROM sessions WHERE transcript != '' AND updated < ?", (time.time() - 86400,)):
            if not Path(s["transcript"]).parent.is_dir():
                self.forget(s["id"])
        with self.tx() as db:
            old = time.time() - EVENT_DAYS * 86400
            for sid, cut in db.execute("SELECT session_id, max(seq) FROM events WHERE ts < ? GROUP BY session_id", (old,)).fetchall():
                db.execute("DELETE FROM events WHERE session_id = ? AND seq <= ?", (sid, cut))
                db.execute("UPDATE sessions SET dropped_seq = max(dropped_seq, ?) WHERE id = ?", (cut, sid))
            used = 0
            for sid, size in db.execute("SELECT e.session_id, sum(length(e.json)) FROM events e JOIN sessions s ON s.id = e.session_id "
                                        "GROUP BY e.session_id ORDER BY s.updated DESC").fetchall():
                used += size
                if used > ALL_EVENT_BYTES:
                    self._trim(db, sid, 0)
            for table, when in (("approvals", "answered"), ("tool_calls", "ended"), ("runs", "ended")):
                db.execute(f"DELETE FROM {table} WHERE {when} < ?", (old,))
            db.execute("DELETE FROM inputs WHERE (state != 'queued' OR kind != 'message') AND created < ?", (old,))
            db.execute("DELETE FROM boots WHERE ended < ?", (old,))

    # ── messages ──
    def find_input(self, sids: Sequence[str], key: str) -> dict[str, Any] | None:
        marks = ",".join("?" * len(sids))
        return self.row(f"SELECT * FROM inputs WHERE idempotency_key = ? AND session_id IN ({marks})", (key, *sids))

    def accept_input(self, sid: str, text: str, *, boot: str, key: str | None = None, text_hash: str = "", kind: str = "message",
                     shown: str = "", typed: dict[str, Any] | None = None, steer: bool = False, client: str = "", run: bool = False,
                     event: Event | None = None) -> tuple[dict[str, Any], bool]:
        """Take a message in, once per *key*. Returns (the message, was it new). With *run* a queued run is made for it."""
        with self.tx() as db:
            if key:
                old = db.execute("SELECT * FROM inputs WHERE session_id = ? AND idempotency_key = ?", (sid, key)).fetchone()
                if old is not None:
                    if old["text_hash"] != text_hash:
                        raise KeyReused("This send key was already used for another message.")
                    return dict(old), False
            iid, rid, now = new_id(), new_id() if run else None, time.time()
            db.execute("INSERT INTO inputs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                       (iid, sid, key, text_hash, kind, seal(text), seal(shown[:2000]), seal(json.dumps(typed or {})), int(steer), S.INPUT_QUEUED, client,
                        boot, rid, now))
            if rid:
                db.execute("INSERT INTO runs (id, session_id, input_id, state, client, boot_id, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (rid, sid, iid, S.QUEUED, client, boot, now))
            if client:
                self._seen(db, client)
            self._event(db, sid, event and (event[0], event[1], {**event[2], "input": iid, "run": rid}), rid)
            return dict(db.execute("SELECT * FROM inputs WHERE id = ?", (iid,)).fetchone()), True

    def set_result(self, input_id: str, result: dict[str, Any]) -> None:
        """What a repeat of this send is answered."""
        with self.tx() as db:
            db.execute("UPDATE inputs SET result = ? WHERE id = ?", (json.dumps(self.clean(result), default=str), input_id))

    def drop_input(self, input_id: str) -> None:
        """The send was refused after all, so its key is free again."""
        with self.tx() as db:
            db.execute("DELETE FROM inputs WHERE id = ?", (input_id,))

    def edit_input(self, sid: str, input_id: str, text: str) -> None:
        """The person changed a message that still waits: a crash must not bring the old words back."""
        with self.tx() as db:
            db.execute("UPDATE inputs SET text = ?, shown = ? WHERE id = ? AND session_id = ? AND state = ?",
                       (text, text[:2000], input_id, sid, S.INPUT_QUEUED))

    def waiting_inputs(self, sid: str) -> list[dict[str, Any]]:
        rows = self.rows("SELECT * FROM inputs WHERE session_id = ? AND state = ? AND kind = 'message' ORDER BY created, rowid", (sid, S.INPUT_QUEUED))
        return [r for r in rows if not r["text"].startswith("ENC:v")]      # locked ones stay stored until the passphrase is back

    def claim_input(self, sid: str, input_id: str, *, boot: str, client: str, run: bool, event: Event | None = None) -> dict[str, Any] | None:
        """The person sends on a message that a crash left behind. None when somebody was faster."""
        with self.tx() as db:
            rid = new_id() if run else None
            if db.execute("UPDATE inputs SET boot_id = ?, run_id = ? WHERE id = ? AND session_id = ? AND state = ? AND run_id IS NULL",
                          (boot, rid, input_id, sid, S.INPUT_QUEUED)).rowcount != 1:
                return None
            if rid:
                db.execute("INSERT INTO runs (id, session_id, input_id, state, client, boot_id, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (rid, sid, input_id, S.QUEUED, client, boot, time.time()))
            self._event(db, sid, event and (event[0], event[1], {**event[2], "input": input_id, "run": rid}), rid)
            return dict(db.execute("SELECT * FROM inputs WHERE id = ?", (input_id,)).fetchone())

    def end_input(self, sid: str, input_id: str, state: str, run_id: str | None = None, event: Event | None = None) -> bool:
        """A waiting message was given to the model, or taken back. False when it was not waiting any more. Its text is in
        the transcript from here on, or not wanted: it is not kept here."""
        with self.tx() as db:
            if not db.execute("SELECT 1 FROM inputs WHERE id = ? AND session_id = ?", (input_id, sid)).fetchone() \
                    or not self._end_input(db, input_id, state, run_id):
                return False
            self._event(db, sid, event and (event[0], event[1], {**event[2], "input": input_id}), run_id)
            return True

    def _end_input(self, db: sqlite3.Connection, input_id: str, state: str, run_id: str | None) -> bool:
        return db.execute("UPDATE inputs SET state = ?, run_id = coalesce(?, run_id), text = '', typed = '{}', shown = '' "
                          "WHERE id = ? AND state = ?", (state, run_id, input_id, S.INPUT_QUEUED)).rowcount == 1

    def recorded(self, run_id: str) -> None:
        """The running turn's prompt is in the transcript: the messages it was made of are not kept here any more."""
        with self.tx() as db:
            if not (self._is(db, run_id, S.RUNNING) or self._is(db, run_id, S.WAITING)):
                return
            for r in db.execute("SELECT id FROM inputs WHERE run_id = ? AND state = ?", (run_id, S.INPUT_QUEUED)).fetchall():
                self._end_input(db, r[0], S.INPUT_STARTED, run_id)

    @staticmethod
    def _seen(db: sqlite3.Connection, client: str) -> None:
        db.execute("INSERT INTO clients VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET last_seen = excluded.last_seen",
                   (client, "local" if client in ("this computer", "terminal", "cli") else "device", client, time.time()))

    # ── runs ──
    def add_run(self, sid: str, *, boot: str, client: str, input_ids: Sequence[str] = (), event: Event | None = None) -> str:
        """A turn that did not come through :meth:`accept_input` begins (typed in the terminal, or a queued message)."""
        rid = new_id()
        with self.tx() as db:
            db.execute("INSERT INTO runs (id, session_id, input_id, state, client, boot_id, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (rid, sid, input_ids[0] if input_ids else None, S.STARTING, client, boot, time.time()))
            for i in input_ids:
                db.execute("UPDATE inputs SET run_id = ? WHERE id = ?", (rid, i))
            self._event(db, sid, event and (event[0], event[1], {**event[2], "run": rid}), rid)
        return rid

    def run(self, run_id: str) -> dict[str, Any] | None:
        return self.row("SELECT * FROM runs WHERE id = ?", (run_id,))

    def live_runs(self, sid: str = "") -> list[dict[str, Any]]:
        marks = ",".join("?" * len(S.LIVE))
        return self.rows(f"SELECT * FROM runs WHERE state IN ({marks})" + (" AND session_id = ?" if sid else "") + " ORDER BY created",
                         (*S.LIVE, *([sid] if sid else [])))

    def move_run(self, run_id: str, to: str, *, event: Event | None = None, stop_reason: str = "", error: str = "") -> None:
        """Change a run's state and write the event that says so."""
        with self.tx() as db:
            self._move(db, run_id, to, stop_reason, error)
            sid = db.execute("SELECT session_id FROM runs WHERE id = ?", (run_id,)).fetchone()[0]
            self._event(db, sid, event, run_id)

    def _move(self, db: sqlite3.Connection, run_id: str, to: str, stop_reason: str = "", error: str = "") -> None:
        row = db.execute("SELECT state, started FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise IllegalTransition(f"there is no run {run_id}")
        if to not in S.MOVES.get(row["state"], ()):
            raise IllegalTransition(f"a run that is {row['state']} cannot become {to}")
        now = time.time()
        db.execute("UPDATE runs SET state = ?, started = coalesce(started, ?), ended = ?, stop_reason = ?, error = ? WHERE id = ?",
                   (to, now if to == S.RUNNING else None, now if to in S.ENDED else None, stop_reason, self.clean(error)[:2000], run_id))
        if to in S.ENDED:
            db.execute("UPDATE inputs SET state = ? WHERE run_id = ? AND state = ?", (S.INPUT_DONE, run_id, S.INPUT_STARTED))
            # stopped before it began: the message was never sent, so it waits for the person again
            db.execute("UPDATE inputs SET run_id = NULL WHERE run_id = ? AND state = ?", (run_id, S.INPUT_QUEUED))

    @staticmethod
    def _is(db: sqlite3.Connection, run_id: str | None, state: str) -> bool:
        row = db.execute("SELECT state FROM runs WHERE id = ?", (run_id,)).fetchone()
        return row is not None and row[0] == state

    # ── requests that wait for the person ──
    def add_request(self, aid: str, sid: str, *, boot: str, run_id: str | None, kind: str, tool: str, args_hash: str, payload: dict[str, Any],
                    expires: float, event: Event) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, NULL)",
                       (aid, sid, run_id, kind, tool, seal(json.dumps(self.clean(payload), ensure_ascii=False, default=str)), args_hash,
                        S.PENDING, boot, time.time(), expires))
            if self._is(db, run_id, S.RUNNING):
                self._move(db, run_id, S.WAITING)
            self._event(db, sid, event, run_id)

    def request(self, aid: str) -> dict[str, Any] | None:
        return self.row("SELECT * FROM approvals WHERE id = ?", (aid,))

    def pending_requests(self, sid: str = "") -> list[dict[str, Any]]:
        rows = self.rows("SELECT * FROM approvals WHERE state = ?" + (" AND session_id = ?" if sid else "") + " ORDER BY created, rowid",
                         (S.PENDING, *([sid] if sid else [])))
        return [r for r in rows if not r["payload"].startswith("ENC:v")]

    def settle_request(self, aid: str, state: str, *, choice: str, by: str, answer: Any = None, args_hash: str | None = None,
                       event: Event | None = None) -> None:
        """Answer a request. The first answer changes the row; every later one raises AlreadyAnswered with that row."""
        with self.tx() as db:
            now = time.time()
            won = db.execute("UPDATE approvals SET state = ?, choice = ?, answer = ?, answered_by = ?, answered = ? "
                             "WHERE id = ? AND state = ? AND args_hash = coalesce(?, args_hash) AND (? != ? OR expires > ?)",
                             (state, choice, seal(json.dumps(self.clean(answer), default=str)), by, now, aid, S.PENDING, args_hash,
                              state, S.SELECTED, now)).rowcount == 1
            row = db.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
            if row is None:
                raise KeyError(aid)
            if not won:
                if row["state"] != S.PENDING:
                    raise AlreadyAnswered(dict(row))
                if args_hash is not None and args_hash != row["args_hash"]:
                    raise ArgumentsChanged("The answer was given for other arguments than the ones that wait.")
                raise AlreadyAnswered({**dict(row), "choice": S.ASK_REFUSALS[row["kind"]], "answered_by": "timeout"})
            if by and state == S.SELECTED:
                self._seen(db, by)
            run = row["run_id"]
            if self._is(db, run, S.WAITING) and not db.execute(
                    "SELECT 1 FROM approvals WHERE run_id = ? AND state = ? LIMIT 1", (run, S.PENDING)).fetchone():
                self._move(db, run, S.RUNNING)
            self._event(db, row["session_id"], event, run)

    # ── tool calls ──
    def add_tool_call(self, sid: str, call_id: str, name: str, args_hash: str, *, boot: str, run_id: str | None, event: Event | None = None) -> None:
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO tool_calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                       (sid, call_id, run_id, name, args_hash, S.TOOL_PENDING, boot, time.time()))
            self._event(db, sid, event, run_id)

    def set_tool_call(self, sid: str, call_id: str, state: str, *, event: Event | None = None) -> None:
        with self.tx() as db:
            ended = time.time() if state not in (S.TOOL_PENDING, S.TOOL_RUNNING) else None
            db.execute("UPDATE tool_calls SET state = ?, ended = ? WHERE session_id = ? AND id = ?", (state, ended, sid, call_id))
            run = db.execute("SELECT run_id FROM tool_calls WHERE session_id = ? AND id = ?", (sid, call_id)).fetchone()
            self._event(db, sid, event, run[0] if run else None)
