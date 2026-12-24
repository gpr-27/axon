"""Changes to memory that wait for a person: what a dream suggests, statement by statement, and typed statements that
contradict something better trusted; and what a file that was changed outside Axon says about a person's own notes.
Nothing here changes a note until the person decides about that one proposal."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from axon.features import memory_files as mf
from axon.memory import edit
from axon.memory import text as tx
from axon.memory.store import FROM_FILE, Store, Who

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
            if q["batch"] not in ("", FROM_FILE, p.id):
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
        scope = st.visible(ws)[p["scope_id"]]
        if p["batch"] == FROM_FILE:
            _accept_file(st, ws, scope, p, old)
            st.settle(ws, pid, "accepted")
            return describe(p)
        actor = f"dream {p['batch']} (accepted)" if p["batch"] else "user (accepted proposal)"
        who = Who("dream", 0.7, actor, quote=p["evidence"], forgets=False, approved=True) if p["batch"] else Who("user", 1.0, actor, quote=p["evidence"], forgets=False)
        if p["op"] == "retire":
            edit.change(ws, scope, old["file"], drop=[old["text"]], who=Who("user", 1.0, actor))                 # type: ignore[index]
        elif p["op"] == "add":
            if p["batch"] and st.buried(ws, p["new_text"]):
                st.settle(ws, pid, "stale")
                raise ValueError(f"Proposal {pid} is out of date: you deleted that statement since. Nothing was changed.")
            edit.change(ws, scope, p["file"], add=[p["new_text"]], title=p["topic"], who=who)
        else:
            edit.change(ws, scope, old["file"], replace={old["text"]: p["new_text"]}, who=who)                    # type: ignore[index]
            if p["op"] == "supersede":
                st.link_superseded(ws, scope, [old["id"]], p["new_text"], p["reason"])                       # type: ignore[index]
        st.settle(ws, pid, "accepted")
        return describe(p)


def reject(st: Store, ws: Path, pid: int) -> str:
    with st.writing():
        p = st.proposal(ws, pid)
        if p is None or p["status"] != "open":
            raise ValueError(f"No open proposal {pid}.")
        if p["batch"] == FROM_FILE:
            _reject_file(st, ws, p)
        st.settle(ws, pid, "rejected")
        return describe(p)


def _accept_file(st: Store, ws: Path, scope: str, p: Any, old: Any) -> None:
    """The file is right. It says so already; only what is known about it changes."""
    who = Who("user", 1.0, "user (accepted proposal)")
    if old is not None and not old["held"]:                            # it is in another note, which still says it
        edit.change(ws, scope, old["file"], drop=[old["text"]], who=Who("user", 1.0, who.actor, forgets=False), note=f"replaced by {p['file']}")
    with st.db.tx():
        new = st.confirm(p["scope_id"], p["new_text"], who) if p["new_text"] else None
        if p["new_text"] and new is None:
            raise ValueError(f"Proposal {p['id']} is out of date: that line is not in the note any more. Nothing was changed.")
        if old is not None and old["held"]:
            st.let_go(old, new["id"] if new is not None else None, who, p["reason"])
        elif old is not None:
            st.link_superseded(ws, scope, [old["id"]], p["new_text"], p["reason"])
        st.db.bump()


def _reject_file(st: Store, ws: Path, p: Any) -> None:
    """The person's own note is right: the file gets it back, and loses what was put in its place."""
    who, scope, old = Who("user", 1.0, "user (rejected proposal)", forgets=False), st.visible(ws)[p["scope_id"]], st.current(p) if p["fact_id"] else None
    if old is None and p["op"] != "add":
        return                                                         # that note changed since: nothing to put back
    note = f"rejected proposal {p['id']}"
    if p["op"] == "add":
        edit.change(ws, scope, p["file"], drop=[p["new_text"]], who=who, note=note)
    elif p["op"] == "supersede" and old["held"]:                       # type: ignore[index]
        edit.change(ws, scope, p["file"], replace={p["new_text"]: old["text"]}, who=who, note=note)               # type: ignore[index]
    elif p["op"] == "supersede":                                       # the old one is in another note, untouched
        edit.change(ws, scope, p["file"], drop=[p["new_text"]], who=who, note=note)
    else:
        edit.change(ws, scope, p["file"], add=[old["text"]], title=Path(p["file"]).stem.replace("-", " "), who=who, note=note)          # type: ignore[index]


def describe(p: Any) -> str:
    new, old = mf.redact(tx.one_line(p["new_text"])), mf.redact(tx.one_line(p["old_text"]))
    return f"{VERB[p['op']]}: " + (f"{old} -> {new}" if new and old else new or old)
