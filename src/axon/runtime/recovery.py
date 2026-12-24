"""After a crash: say what was cut, and run nothing again.

Runs whose process is gone become ``interrupted``, what they asked the person expires, and tool calls that had started
become ``unknown``. The transcript gets a result for every call without one, so that the next request to a model is well
formed. Messages that never reached the model stay queued; the person decides about them."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axon.runtime import states as S
from axon.runtime.store import Store

RESTART = "restart"                      # who "answered" a request that a crash ended
NOT_STARTED = ("Axon stopped while this call was waiting to start, so it may not have run. Check the current state before you make it again.")
MESSAGE = "Axon stopped while this turn was running, so it was cut off. Nothing was run again."

Record = Callable[[Path], Any]           # session folder -> the record a page reads (dash_runtime.EventLog): seq, append, flush


def process_is_live(owner: str) -> bool:
    from axon.session import lease
    try:
        info = json.loads(owner)
    except ValueError:
        return False
    return isinstance(info, dict) and lease._is_live(info)


def live_boots(store: Store, running_here: set[str]) -> list[str]:
    """The server starts that still go on. *running_here* are the ones of this process."""
    from axon.session import lease
    return [*running_here, *(b["id"] for b in store.rows("SELECT id, owner FROM boots WHERE ended IS NULL")
                             if b["id"] not in running_here and process_is_live(b["owner"]) and not lease.is_mine(json.loads(b["owner"])))]


def recover(store: Store, running_here: set[str], record: Record | None = None, only: str = "") -> list[dict[str, Any]]:
    """Clean up after processes that are gone, in every session or *only* one. A session that another live process holds is
    left alone. Returns one entry per session that was changed: {session, runs, calls, requests, waiting}."""
    going = live_boots(store, running_here)
    marks = ",".join("?" * len(going))
    live = ",".join("?" * len(S.LIVE))
    found = store.rows(f"SELECT DISTINCT session_id AS id FROM runs WHERE boot_id NOT IN ({marks}) AND state IN ({live}) "
                       f"UNION SELECT session_id FROM approvals WHERE boot_id NOT IN ({marks}) AND state = 'pending' "
                       f"UNION SELECT session_id FROM tool_calls WHERE boot_id NOT IN ({marks}) AND state IN ('pending', 'in_progress')",
                       (*going, *S.LIVE, *going, *going))
    out = [r for r in (_session(store, s["id"], going, record) for s in found if not only or s["id"] == only) if r]
    if not only:
        with store.tx() as db:
            db.execute(f"UPDATE boots SET ended = ? WHERE ended IS NULL AND id NOT IN ({marks})", (time.time(), *going))
    return out


def _session(store: Store, sid: str, going: list[str], record: Record | None) -> dict[str, Any] | None:
    from axon.session import children, lease
    s = store.row("SELECT * FROM sessions WHERE id = ?", (sid,)) or {}
    transcript = Path(s["transcript"]) if s.get("transcript") else None
    marks = ",".join("?" * len(going))
    calls = store.rows(f"SELECT * FROM tool_calls WHERE session_id = ? AND boot_id NOT IN ({marks}) AND state IN ('pending', 'in_progress')",
                       (sid, *going))
    if transcript is not None and transcript.is_file():
        holder = lease.holder(lease.folder_for(transcript))
        if holder is not None and not lease.is_mine(holder):
            return None
        if holder is None:                # else this process has it open, and its agent answered the calls when it loaded them
            from axon.session.store import close_open_calls
            if not close_open_calls(transcript, {c["id"]: NOT_STARTED for c in calls if c["state"] == S.TOOL_PENDING}):
                return None               # another process took it in this moment
        children.stop_orphans(transcript.parent)
    log = record(transcript.parent) if record is not None and transcript is not None else None
    events: list[tuple[int, str, dict[str, Any]]] = []
    with store.tx() as db:
        seq = db.execute("SELECT last_seq FROM sessions WHERE id = ?", (sid,)).fetchone()
        n, now = max(int(seq[0]) if seq else 0, log.seq if log is not None else 0), time.time()

        def event(kind: str, data: dict[str, Any], run: str | None) -> None:
            nonlocal n
            n += 1
            store._event(db, sid, (n, kind, {**data, "ts": now}), run)
            events.append((n, kind, {**data, "ts": now}))

        asks = db.execute(f"SELECT * FROM approvals WHERE session_id = ? AND boot_id NOT IN ({marks}) AND state = 'pending'", (sid, *going)).fetchall()
        for a in asks:
            choice = S.ASK_REFUSALS[a["kind"]]
            db.execute("UPDATE approvals SET state = ?, choice = ?, answered_by = ?, answered = ? WHERE id = ?", (S.EXPIRED, choice, RESTART, now, a["id"]))
            said = {"approval": {"choice": choice, "tool": a["tool"]}, "question": {"labels": None}, "elicit": {"action": choice}}[a["kind"]]
            event(a["kind"] + "_resolved", {"id": a["id"], **said, "by": RESTART}, a["run_id"])
        for c in calls:
            state = S.TOOL_UNKNOWN if c["state"] == S.TOOL_RUNNING else S.TOOL_FAILED
            db.execute("UPDATE tool_calls SET state = ?, ended = ? WHERE session_id = ? AND id = ?", (state, now, sid, c["id"]))
        live = ",".join("?" * len(S.LIVE))
        runs = db.execute(f"SELECT id, state FROM runs WHERE session_id = ? AND boot_id NOT IN ({marks}) AND state IN ({live})", (sid, *going, *S.LIVE)).fetchall()
        for r in runs:
            db.execute("UPDATE runs SET state = ?, ended = ?, error = ? WHERE id = ?", (S.INTERRUPTED, now, MESSAGE, r["id"]))
            db.execute("UPDATE inputs SET state = ? WHERE run_id = ? AND state = ?", (S.INPUT_DONE, r["id"], S.INPUT_STARTED))
            db.execute("UPDATE inputs SET run_id = NULL WHERE run_id = ? AND state = ?", (r["id"], S.INPUT_QUEUED))
            event("interrupted", {"message": MESSAGE, "by": RESTART, "run": r["id"], "was": r["state"]}, r["id"])
        waiting = db.execute("SELECT count(*) FROM inputs WHERE session_id = ? AND state = ? AND kind = 'message'", (sid, S.INPUT_QUEUED)).fetchone()[0]
    if log is not None:
        for number, kind, data in events:
            if kind != "interrupted" or data["was"] not in (S.QUEUED, S.STARTING):       # nothing of those was on the page
                log.append(kind, data, now, number)
        log.flush()
    return {"session": sid, "runs": [r["id"] for r in runs], "calls": {c["id"]: c["state"] for c in calls},
            "requests": [a["id"] for a in asks], "waiting": waiting}
