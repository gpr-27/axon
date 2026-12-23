"""``~/.axon/memory.db``: schema, transactions and the lock that makes a change to files and database one step.

Two locks, both SQLite's own, so a process that dies releases them:

* :meth:`Db.writing` is held for a whole change (read the note, decide, write file, index and history). It is a
  transaction on the small side file ``memory.lock``, shared by every Axon process on this home.
* :meth:`Db.tx` is one ``BEGIN IMMEDIATE`` transaction on the database itself.
"""
from __future__ import annotations

import contextlib
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

SCHEMA = 1
LOCK_WAIT_S = 20.0

_TABLES = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scopes(id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN('global','project','repo','session','task','browser','agent')),
  root TEXT NOT NULL, key TEXT NOT NULL UNIQUE, created REAL NOT NULL, imported REAL, backup TEXT NOT NULL DEFAULT '', problem TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, scope_id INTEGER NOT NULL REFERENCES scopes(id) ON DELETE CASCADE, file TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT '', sha TEXT NOT NULL, mtime INTEGER NOT NULL DEFAULT 0, size INTEGER NOT NULL DEFAULT -1,
  UNIQUE(scope_id, file));
CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, scope_id INTEGER NOT NULL REFERENCES scopes(id) ON DELETE CASCADE,
  doc_id INTEGER REFERENCES documents(id) ON DELETE SET NULL, position INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL CHECK(kind IN('semantic','episodic','procedural')), topic TEXT NOT NULL DEFAULT '', slot TEXT NOT NULL DEFAULT '',
  polarity INTEGER NOT NULL DEFAULT 1, text TEXT NOT NULL, norm TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN('active','superseded','retired')), origin TEXT NOT NULL, trust REAL NOT NULL, confidence REAL NOT NULL,
  importance REAL NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0, valid_until REAL, created REAL NOT NULL, updated REAL NOT NULL,
  said_at REAL NOT NULL, ended_at REAL, last_used REAL, uses INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1, superseded_by INTEGER REFERENCES facts(id) ON DELETE SET NULL,
  reason TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS facts_scope ON facts(scope_id, status);
CREATE INDEX IF NOT EXISTS facts_doc ON facts(doc_id, status, position);
CREATE INDEX IF NOT EXISTS facts_slot ON facts(scope_id, slot) WHERE slot <> '';
CREATE TABLE IF NOT EXISTS fact_versions(fact_id INTEGER NOT NULL REFERENCES facts(id) ON DELETE CASCADE, version INTEGER NOT NULL, text TEXT NOT NULL,
  actor TEXT NOT NULL, session TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', ts REAL NOT NULL, PRIMARY KEY(fact_id, version));
CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, fact_id INTEGER NOT NULL REFERENCES facts(id) ON DELETE CASCADE, kind TEXT NOT NULL,
  session TEXT NOT NULL DEFAULT '', quote TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tombstones(id INTEGER PRIMARY KEY, scope_id INTEGER NOT NULL REFERENCES scopes(id) ON DELETE CASCADE,
  exact_hmac TEXT NOT NULL, shingles TEXT NOT NULL, hard TEXT NOT NULL, polarity INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT '', ts REAL NOT NULL, UNIQUE(scope_id, exact_hmac));
CREATE TABLE IF NOT EXISTS proposals(id INTEGER PRIMARY KEY, scope_id INTEGER NOT NULL REFERENCES scopes(id) ON DELETE CASCADE, batch TEXT NOT NULL DEFAULT '',
  op TEXT NOT NULL CHECK(op IN('add','merge','supersede','retire')), file TEXT NOT NULL DEFAULT '', old_text TEXT NOT NULL DEFAULT '', new_text TEXT NOT NULL DEFAULT '',
  topic TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '', trust REAL NOT NULL DEFAULT 0.4,
  fact_id INTEGER, base_version INTEGER,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN('open','accepted','rejected','stale')), created REAL NOT NULL, decided REAL);
CREATE TABLE IF NOT EXISTS retrieval_log(id INTEGER PRIMARY KEY, session TEXT NOT NULL, turn INTEGER NOT NULL, fact_id INTEGER NOT NULL,
  rank INTEGER NOT NULL, score REAL NOT NULL, why TEXT NOT NULL, tokens INTEGER NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS log_session ON retrieval_log(session, turn);
CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, scope_id INTEGER NOT NULL REFERENCES scopes(id) ON DELETE CASCADE, file TEXT NOT NULL,
  ws TEXT NOT NULL, base_sha TEXT NOT NULL, text TEXT, who TEXT NOT NULL, action TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS fact_vectors(fact_id INTEGER NOT NULL REFERENCES facts(id) ON DELETE CASCADE, identity TEXT NOT NULL, dim INTEGER NOT NULL,
  vec BLOB NOT NULL, PRIMARY KEY(fact_id, identity));
"""

# How an older database becomes the current one: {version it has: statements that bring it to the next version}. The tables
# above always describe SCHEMA; whoever changes them raises SCHEMA and adds the step here.
MIGRATIONS: dict[int, tuple[str, ...]] = {}


class StoreUnavailable(OSError):
    """The memory database cannot be used now. The Markdown notes still can."""


class StoreBusy(StoreUnavailable):
    """Another process holds the write lock."""


class Db:
    def __init__(self, path: Path, lock_wait_s: float = LOCK_WAIT_S) -> None:
        self.path, self.lock_path = Path(path), Path(path).with_name("memory.lock")
        self.wait = lock_wait_s
        self.pid = os.getpid()
        self._mutex = threading.RLock()
        self._depth = 0
        self._tx_depth = 0
        self.fts = self.trigram = False
        self._lock_conn: sqlite3.Connection | None = None
        self.conn = self._connect(self.path)
        try:
            self._prepare()
        except BaseException:
            self.conn.close()
            raise

    def _connect(self, path: Path) -> sqlite3.Connection:
        from axon import storage
        try:
            storage.make_dirs(path.parent)
            if not path.exists():
                with contextlib.suppress(FileExistsError):
                    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
            c = sqlite3.connect(str(path), timeout=self.wait, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            return c
        except (OSError, sqlite3.Error) as e:
            raise StoreUnavailable(f"The memory database {path} cannot be opened ({e}).") from e

    def _prepare(self) -> None:
        c = self.conn
        try:
            c.execute(f"PRAGMA busy_timeout={int(self.wait * 1000)}")
            for attempt in range(50):                    # switching to WAL needs the file alone for a moment
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError:
                    if attempt == 49:
                        raise
                    time.sleep(0.05)
            for p in ("synchronous=FULL", "foreign_keys=ON", "secure_delete=ON"):
                c.execute("PRAGMA " + p)
            c.execute("BEGIN IMMEDIATE")
            try:
                self._upgrade()
                for stmt in _TABLES.split(";\n"):
                    if stmt.strip():
                        c.execute(stmt)
                for k, v in (("schema", str(SCHEMA)), ("revision", "1"), ("hmac_key", secrets.token_hex(32))):
                    c.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (k, v))
                self.fts = self._make_fts("facts_fts", "porter unicode61")
                self.trigram = self._make_fts("facts_tri", "trigram")
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        except sqlite3.Error as e:
            raise StoreUnavailable(f"The memory database {self.path} cannot be used ({e}).") from e

    def _upgrade(self) -> None:
        """Bring an older database to SCHEMA, one step at a time, inside the caller's transaction: all steps or none."""
        c = self.conn
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
            return
        row = c.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        have = int(row[0]) if row else SCHEMA
        if have > SCHEMA:
            raise StoreUnavailable("The memory database was written by a newer version of Axon. Update Axon to use it.")
        for version in range(have, SCHEMA):
            if version not in MIGRATIONS:
                raise StoreUnavailable(f"The memory database has version {version}, which this Axon cannot upgrade.")
            for stmt in MIGRATIONS[version]:
                c.execute(stmt)
            c.execute("UPDATE meta SET value=? WHERE key='schema'", (str(version + 1),))

    def _make_fts(self, name: str, tokenizer: str) -> bool:
        """Full-text index, when this SQLite has it. Without it, search compares words in Python."""
        try:
            self.conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {name} USING fts5(text, context, tokenize='{tokenizer}')")
        except sqlite3.OperationalError:
            return False
        with contextlib.suppress(sqlite3.OperationalError):            # SQLite before 3.42 has no such option
            self.conn.execute(f"INSERT INTO {name}({name}, rank) VALUES('secure-delete', 1)")
        return True

    # ── locks and transactions ──────────────────────────────────────────────
    @contextlib.contextmanager
    def writing(self, wait_s: float | None = None) -> Iterator[bool]:
        """Hold the write lock of this Axon home. Yields True for the outermost holder. Raises :class:`StoreBusy`
        when another process keeps it for longer than the wait."""
        with self._mutex:
            if self._depth == 0:
                self._take(self.wait if wait_s is None else wait_s)
            self._depth += 1
            try:
                yield self._depth == 1
            finally:
                self._depth -= 1
                if self._depth == 0 and self._lock_conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        self._lock_conn.execute("ROLLBACK")

    def _take(self, wait: float) -> None:
        if self._lock_conn is None:
            self._lock_conn = self._connect(self.lock_path)
        end = time.monotonic() + wait
        self._lock_conn.execute("PRAGMA busy_timeout=0")
        while True:                                      # short even steps: SQLite's own back-off starves a waiting writer
            try:
                self._lock_conn.execute("BEGIN EXCLUSIVE")
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) and "busy" not in str(e):
                    raise StoreUnavailable(f"The memory lock cannot be taken ({e}).") from e
                if time.monotonic() >= end:
                    raise StoreBusy("Another Axon process is writing to memory. Try again in a moment.") from e
                time.sleep(0.004)

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One transaction. A nested one joins it."""
        with self._mutex:
            outer = self._tx_depth == 0
            try:
                if outer:
                    self.conn.execute("BEGIN IMMEDIATE")
                self._tx_depth += 1
                try:
                    yield self.conn
                except BaseException:
                    self._tx_depth -= 1
                    if outer:
                        self.conn.execute("ROLLBACK")
                    raise
                self._tx_depth -= 1
                if outer:
                    self.conn.execute("COMMIT")
            except sqlite3.Error as e:
                raise StoreUnavailable(f"The memory database could not be written ({e}).") from e

    def all(self, sql: str, args: Any = ()) -> list[sqlite3.Row]:
        with self._mutex:
            try:
                return self.conn.execute(sql, args).fetchall()
            except sqlite3.Error as e:
                raise StoreUnavailable(f"The memory database could not be read ({e}).") from e

    def one(self, sql: str, args: Any = ()) -> sqlite3.Row | None:
        rows = self.all(sql, args)
        return rows[0] if rows else None

    # ── small values ────────────────────────────────────────────────────────
    def meta(self, key: str, default: str = "") -> str:
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return str(r[0]) if r else default

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def revision(self) -> int:
        return int(self.meta("revision", "0"))

    def bump(self) -> None:
        with self.tx() as c:
            c.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")

    def scrub(self, wait_s: float = 5.0) -> bool:
        """After an erase: rewrite the search index and empty the write-ahead log, so no old page keeps the text.
        False: a reader kept the log open for ``wait_s``, so the erased text may still be in ``memory.db-wal``."""
        with self._mutex:
            for name, on in (("facts_fts", self.fts), ("facts_tri", self.trigram)):
                if on:
                    self.conn.execute(f"INSERT INTO {name}({name}) VALUES('optimize')")
            end = time.monotonic() + wait_s
            self.conn.execute(f"PRAGMA busy_timeout={int(max(wait_s, 0.05) * 1000)}")
            try:
                self.conn.execute("VACUUM")
                while True:                              # SQLite reports "busy" in the row, not as an error
                    if not self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                        return True
                    if time.monotonic() >= end:
                        return False
                    time.sleep(0.05)
            except sqlite3.OperationalError:
                return False
            finally:
                self.conn.execute(f"PRAGMA busy_timeout={int(self.wait * 1000)}")

    def close(self) -> None:
        for c in (self._lock_conn, self.conn):
            if c is not None:
                with contextlib.suppress(sqlite3.Error):
                    c.close()
        self._lock_conn = None
