"""The runtime as other parts of Axon use it: send a message, follow the events, answer a request, stop a run.

A :class:`RuntimeCore` belongs to one server start. A chat that has an agent is *attached*: its host does the work, and
this passes calls on. A chat without one can still be read, and a message sent to it waits."""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Protocol

from axon import storage
from axon.runtime import recovery
from axon.runtime import states as S
from axon.runtime.store import AlreadyAnswered, Store, new_id

KEY_RE = re.compile(r"[A-Za-z0-9_\-]{8,100}")
_running: set[str] = set()               # the boot ids of this process that are open


class Host(Protocol):
    """What runs the agent of a chat (features/dash_runtime.py: Runtime)."""
    session_id: str

    def send(self, line: str, *, client_id: str | None = None, client: str = "", steer: bool = True) -> dict[str, Any]: ...
    def settle(self, aid: str, kind: str, value: Any, by: str, args_hash: str | None = None) -> None: ...
    def cancel(self) -> bool: ...


def default_path() -> Path:
    return storage.axon_home() / "run" / "axon.db"


def _owner(name: str) -> dict[str, Any]:
    from axon.session import lease
    return {"pid": os.getpid(), "host": socket.gethostname(), "owner": name, "started": time.time(), "machine": lease.machine_id(),
            "process_start": lease._own_key(os.getpid())}


class RuntimeCore:
    def __init__(self, store: Store, owner: str = "dashboard") -> None:
        self.store = store
        self.boot_id = new_id()
        self._hosts: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._lock = threading.Lock()
        store.add_boot(self.boot_id, _owner(owner))
        _running.add(self.boot_id)

    def close(self) -> None:
        """The server stops in an orderly way. What it left unfinished is cleaned up at the next start."""
        _running.discard(self.boot_id)
        try:
            self.store.end_boot(self.boot_id)
        finally:
            self.store.close()

    def recover(self, record: recovery.Record | None = None, only: str = "") -> list[dict[str, Any]]:
        return recovery.recover(self.store, set(_running), record, only)

    # ── chats that have an agent here ──
    def attach(self, host: Host) -> None:
        with self._lock:
            self._hosts.add(host)

    def detach(self, host: Host) -> None:
        with self._lock:
            self._hosts.discard(host)

    def hosts(self) -> list[Any]:
        with self._lock:
            return list(self._hosts)

    def host(self, session: str) -> Any | None:
        return next((h for h in self.hosts() if h.session_id == session), None)

    # ── what a client does ──
    def submit_input(self, session: str, text: str, *, client_id: str | None = None, client: str = "", steer: bool = True) -> dict[str, Any]:
        """Send a message. A repeat with the same *client_id* returns what the first one returned and starts nothing. In a chat
        without an agent here the message is kept and shown, and runs when the person sends it on."""
        host = self.host(session)
        if host is not None:
            return host.send(text, client_id=client_id, client=client, steer=steer)
        row, new = self.store.accept_input(session, text, boot=self.boot_id, key=client_id, text_hash=S.args_hash("message", text),
                                           shown=text, steer=steer, client=client, event=(None, "queued", {"text": text[:2000], "steer": steer}))
        if new:
            self.store.set_result(row["id"], {"queued": True, "waiting": True, "input": row["id"]})
        return self.repeat(row) if not new else {"queued": True, "waiting": True, "input": row["id"]}

    @staticmethod
    def repeat(row: dict[str, Any]) -> dict[str, Any]:
        """The answer to a send that came again."""
        first = json.loads(row["result"]) if row["result"] else {"queued": row["run_id"] is None, "input": row["id"], "run": row["run_id"]}
        return {**first, "repeated": True}

    def read_events(self, session: str, after: int = 0, *, limit: int = 1000, wait: float = 0.0) -> dict[str, Any]:
        """The stored events after number *after*. ``next`` is the number to ask with the next time. When some of them are
        gone the answer holds a ``snapshot`` instead, and ``next`` goes on from it. ``replay_complete``: there are no more now.

        A running answer is stored in bursts of a few seconds; its live text comes from the host's own stream."""
        end = time.monotonic() + wait
        while True:
            with self.store.changed:
                seen = self.store.version
            events, gap = self.store.events(session, after, limit)
            if gap:
                snap = self.snapshot(session)
                return {"events": [], "gap": True, "snapshot": snap, "next": snap["seq"], "replay_complete": True}
            left = end - time.monotonic()
            if events or left <= 0:
                nxt = events[-1]["seq"] if events else after
                return {"events": events, "gap": False, "next": nxt, "replay_complete": not self.store.events(session, nxt, 1)[0]}
            with self.store.changed:
                if self.store.version == seen:
                    self.store.changed.wait(min(left, 1.0))     # another process may write too, and does not wake this one

    def snapshot(self, session: str) -> dict[str, Any]:
        """What a client that knows nothing needs: the state, what waits for an answer, and the newest events."""
        s = self.store.row("SELECT * FROM sessions WHERE id = ?", (session,)) or {"last_seq": 0, "dropped_seq": 0}
        newest = self.store.rows("SELECT seq FROM events WHERE session_id = ? ORDER BY seq DESC LIMIT 1 OFFSET 300", (session,))
        events, _ = self.store.events(session, max(s["dropped_seq"], newest[0]["seq"] if newest else 0), 300)
        events = [e for e in events if e["seq"] <= s["last_seq"]]
        runs = self.store.live_runs(session)
        return {"session": session, "seq": s["last_seq"], "state": S.session_state([r["state"] for r in runs]),
                "runs": [{k: r[k] for k in ("id", "state", "client", "created", "started")} for r in runs],
                "requests": self.requests(session), "waiting": self.waiting(session), "events": events}

    def requests(self, session: str = "") -> list[dict[str, Any]]:
        """What waits for the person's answer."""
        return [{"id": r["id"], "session": r["session_id"], "run": r["run_id"], "kind": r["kind"], "tool": r["tool"], "args_hash": r["args_hash"],
                 "expires": r["expires"], **json.loads(r["payload"]), **({"options": S.permission_options()} if r["kind"] == "approval" else {})}
                for r in self.store.pending_requests(session)]

    def waiting(self, session: str) -> list[dict[str, Any]]:
        """Messages that no agent of this server has in its queue: a crash or a closed terminal left them. Shown, never run by itself."""
        mine = {i for h in self.hosts() for i in getattr(h, "queued_inputs", lambda: ())()}
        now = time.time()                # one that was taken in here a moment ago is on its way into the agent's queue
        return [{"input": r["id"], "messageId": r["id"], "text": r["shown"], "steer": bool(r["steer"]), "created": r["created"], "client": r["client"]}
                for r in self.store.waiting_inputs(session) if r["id"] not in mine and r["run_id"] is None
                and (r["boot_id"] != self.boot_id or now - r["created"] > 2)]

    def answer(self, aid: str, value: Any, *, by: str, args_hash: str | None = None) -> None:
        """Answer a request. Raises AlreadyAnswered (first answer wins), ArgumentsChanged or KeyError. For an approval
        *value* is an option id: once, always, rule or deny."""
        row = self.store.request(aid)
        if row is None:
            raise KeyError(aid)
        if row["state"] != S.PENDING:
            raise AlreadyAnswered(row)
        host = self.host(row["session_id"])
        if host is None:                 # whoever asked is in another process: only that one may answer it
            raise KeyError(aid)
        host.settle(aid, row["kind"], value, by, args_hash)

    def cancel(self, run_id: str) -> bool:
        """Stop a run. What waits for an answer is settled as cancelled. False when the run had ended or is not run here."""
        run = self.store.run(run_id)
        host = self.host(run["session_id"]) if run and run["state"] in S.LIVE else None
        return bool(host is not None and getattr(host, "run_id", None) == run_id and host.cancel())


def open_core(path: Path | str | None = None, *, owner: str = "dashboard", clean: Any = None) -> RuntimeCore:
    """Open ``AXON_HOME/run/axon.db`` (or *path*). Raises StoreError with a text for the person when that is not possible."""
    store = Store(path or default_path(), **({"clean": clean} if clean else {}))
    try:
        return RuntimeCore(store, owner)
    except BaseException:
        store.close()
        raise


def forget_session(session: str) -> None:
    """A chat was deleted: drop what the runtime kept of it. Best effort, and the next start does it too."""
    path = default_path()
    if not path.is_file():
        return
    from axon.runtime.store import StoreError
    try:
        store = Store(path)
    except StoreError:
        return                           # a newer or damaged file: not this process's to change
    try:
        store.forget(session)
    except StoreError:
        pass                             # tidy() removes it a day later
    finally:
        store.close()
