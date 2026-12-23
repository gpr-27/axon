"""Changes to memory that wait for a person: what a dream suggests, statement by statement, and typed statements that
contradict something better trusted. Nothing here changes a note until :func:`accept` is called for that one proposal."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from axon.features import memory_files as mf
from axon.memory import edit
from axon.memory import text as tx
from axon.memory.store import Store, Who

VERB = {"add": "add", "merge": "reword", "supersede": "replace", "retire": "remove"}


def from_dream(st: Store, ws: Path, p: Any, originals: dict[str, str]) -> int:
    """The dream's new notes as single changes. ``originals``: file -> text of the notes the model saw."""
    from axon.memory.store import read_note
    old = [(f, u.text) for f, raw in originals.items() if f in (p.shown or []) for u in tx.units(read_note(raw, f).body)]
    kept = {n.file for n in p.notes} | {f for f in originals if f not in {d["file"] for d in p.dropped}}
    new = [(n, u.text) for n in p.notes for u in tx.units(n.body)]
    new_norms = {tx.norm(t) for _n, t in new}
    rewritten = {n.file for n in p.notes}
    gone = [(f, t) for f, t in old if tx.norm(t) not in new_norms and (f in rewritten or f not in kept)]
    have = {tx.norm(t) for _f, t in old}
    why_dropped = {d["file"]: d["reason"] for d in p.dropped}
    with st.writing():
        for q in st.proposals(ws):
            if q["batch"] and q["batch"] != p.id:
                st.settle(ws, q["id"], "stale")                     # an earlier dream worked from older notes
        n = 0
        for note, t in new:
            if tx.norm(t) in have or st.buried(ws, t):
                continue
            cl = tx.claim(t)
            was = next((g for g in gone if tx.contradicts(cl, tx.claim(g[1]))), None)
            op, why = "supersede", tx.contradicts(cl, tx.claim(was[1])) if was else ""
            if was is None:
                was = max(gone, key=lambda g: tx.alike(cl.key, tx.key(g[1])), default=None)
                if was is not None and not (tx.same(cl, tx.claim(was[1])) or tx.alike(cl.key, tx.key(was[1])) >= 0.5):
                    was = None
                op, why = ("merge", "says the same in other words") if was else ("add", "found in earlier chats or notes")
            if was is not None:
                gone.remove(was)
            st.propose(ws, op, new=t, old=was[1] if was else "", file=was[0] if was else note.file, topic=note.name, reason=why, batch=p.id)
            n += 1
        for f, t in gone:
            st.propose(ws, "retire", old=t, file=f, reason=why_dropped.get(f, "") or "the dream left it out", batch=p.id)
            n += 1
    return n


def accept(st: Store, ws: Path, pid: int) -> str:
    """Make one proposed change. Raises ValueError when it cannot be made any more; then nothing changed."""
    with st.writing():
        st.sync(ws)
        p = st.proposal(ws, pid)
        if p is None or p["status"] != "open":
            raise ValueError(f"No open proposal {pid}.")
        old = st.current(p) if p["op"] != "add" else None
        if p["op"] != "add" and old is None:
            st.settle(ws, pid, "stale")
            raise ValueError(f"Proposal {pid} is out of date: the note it is about changed since. Nothing was changed.")
        actor = f"dream {p['batch']} (accepted)" if p["batch"] else "user (accepted proposal)"
        who = Who("dream", 0.7, actor, quote=p["evidence"], forgets=False) if p["batch"] else Who("user", 1.0, actor, quote=p["evidence"], forgets=False)
        if p["op"] == "retire":
            edit.change(ws, "project", old["file"], drop=[old["text"]], who=Who("user", 1.0, actor))             # type: ignore[index]
        elif p["op"] == "add":
            if p["batch"] and st.buried(ws, p["new_text"]):
                st.settle(ws, pid, "stale")
                raise ValueError(f"Proposal {pid} is out of date: you deleted that statement since. Nothing was changed.")
            edit.change(ws, "project", p["file"], add=[p["new_text"]], title=p["topic"], who=who)
        else:
            edit.change(ws, "project", old["file"], replace={old["text"]: p["new_text"]}, who=who)                # type: ignore[index]
            if p["op"] == "supersede":
                st.link_superseded(ws, "project", [old["id"]], p["new_text"], p["reason"])                       # type: ignore[index]
        st.settle(ws, pid, "accepted")
        return describe(p)


def reject(st: Store, ws: Path, pid: int) -> str:
    with st.writing():
        p = st.proposal(ws, pid)
        if p is None or p["status"] != "open":
            raise ValueError(f"No open proposal {pid}.")
        st.settle(ws, pid, "rejected")
        return describe(p)


def describe(p: Any) -> str:
    new, old = mf.redact(tx.one_line(p["new_text"])), mf.redact(tx.one_line(p["old_text"]))
    return f"{VERB[p['op']]}: " + (f"{old} -> {new}" if new and old else new or old)
