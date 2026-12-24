"""Automatic project memory: durable facts you state while working are saved to this project's auto memory.

How it works (and what it costs): at the start of each turn the user's own words are checked with a few regular
expressions for durable statements ("we use pytest, not unittest", "never push to main without asking", "remember
that ...", "run the tests with `make test`", "we decided to ...", "this project uses ..."). No model call is made,
so a turn pays no extra tokens, money or latency (well under a millisecond), and nothing here can block or fail a turn.

Facts land in four small topic files in the project's memory folder (preferences, conventions, commands,
project-facts) plus the MEMORY.md index, as one-line bullets. A fact that is already there (or says the same thing
shorter) is not added again; a fuller restatement replaces the shorter one; a new value for the same thing replaces the
old one, whose history stays. What you deleted is not saved again, and what contradicts something you wrote yourself
waits as a proposal (``/memory proposals``). Each file keeps at most MAX_BULLETS lines; older ones move to ``<file>-older.md``.
Text that looks like a secret is never saved, and long text, code blocks and questions are ignored.
What the agent itself discovers (how to run the tests, key paths) is written by the model with its file tools, as
the system prompt tells it to; ``saved_notice`` reports those writes the same way.
"""
from __future__ import annotations

import contextvars
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

from axon.features import memory_files as mf
from axon.memory import extract

MAX_BULLETS = 40

# (file, note name, memory type)
TOPICS = {
    "preferences": ("preferences.md", "Preferences", "user"),
    "conventions": ("conventions.md", "Conventions and rules", "feedback"),
    "commands": ("commands.md", "Commands", "reference"),
    "facts": ("project-facts.md", "Project facts and decisions", "project"),
}


Fact = extract.Fact


def extract_facts(text: str) -> list[Fact]:
    """Durable statements in what the user typed (at most ``extract.MAX_PER_TURN``). Pure; no I/O."""
    return extract.by_rules(text)


def _bullets(body: str) -> tuple[list[str], list[str]]:
    """(head lines that are not bullets, bullet texts)."""
    head: list[str] = []
    bullets: list[str] = []
    for ln in body.splitlines():
        t = ln.strip()
        if t.startswith(("- ", "* ")):
            bullets.append(t[2:].strip())
        elif bullets:
            if t:
                bullets.append(t)        # continuation text stays with the list
        else:
            head.append(ln)
    return [h for h in head if h.strip()], bullets


def _merge(bullets: list[str], fact: str) -> tuple[list[str], bool]:
    """Add ``fact`` unless covered; replace a shorter version of the same statement. (new list, changed)"""
    from axon.memory import text as tx
    new = tx.claim(fact)
    out = list(bullets)
    for i, b in enumerate(out):
        same = tx.same(new, tx.claim(b))
        if same == "fuller":
            out[i] = fact                       # the new wording says more: update in place
        if same:
            return out, same == "fuller"
    out.append(fact)
    return out[-MAX_BULLETS:], True


def save_facts(ws: Path, facts: list[Fact]) -> list[Fact]:
    """Write the facts into the project's topic files; returns the ones that changed something."""
    from axon.features import memory_history as mh
    from axon.memory import store as ms
    st = ms.get()
    if st is None:
        # Without the database nobody can tell what was deleted on purpose, so nothing is saved by itself.
        return _save_plain(ws, facts) if ms.why_off().startswith("switched off") else []
    saved: list[Fact] = []
    session = mh._SESSION.get()
    with mh.writing_as("auto-capture", session), st.writing():
        st.sync(ws)
        if any(f.scope != "session" for f in facts) and st.plain(ws, "project") and st.state(ws)["reading"]:
            raise ms.StoreBusy("The notes are still being read in.")
        for f in facts:
            who = ms.Who("said", 1.0 if f.explicit else 0.7, "auto-capture", session, f.quote, forgets=False)
            if f.scope == "session":
                if session and st.note_for("session", f.text, who, session=session) is not None:
                    saved.append(f)
                continue
            d = st.decide(ws, "project", f.text, who)
            if d.action == "known":
                st.seen_again(d.old[0]["id"], who, st.visible(ws))
            elif d.action == "propose":
                for old in d.old:
                    st.propose(ws, "supersede", new=f.text, old=old["text"], file=old["file"] or "", topic=f.topic, reason=d.reason,
                               evidence=f.quote, trust=who.trust)
                saved.append(replace(f, replaced=d.old[0]["text"], asks=True))
            elif d.action in ("add", "fuller", "supersede"):
                _store_fact(st, ws, f, d, who)
                for old in d.old if d.action == "add" else ():               # both may be true: the person can say that the older one is not
                    st.propose(ws, "retire", old=old["text"], file=old["file"] or "", reason=f"perhaps out of date since \"{f.text[:80]}\"", evidence=f.quote, trust=who.trust)
                saved.append(replace(f, replaced=d.old[0]["text"] if d.action == "supersede" else ""))
    return saved


def _store_fact(st: Any, ws: Path, f: Fact, d: Any, who: Any) -> None:
    from axon.memory import edit
    fname, title, typ = TOPICS[f.topic]
    here = [o for o in d.old if not o["held"]] if d.action != "add" else []
    first, *rest = here or [None]
    if first is not None:                                   # the new wording takes the old one's place
        edit.change(ws, "project", first["file"], replace={first["text"]: f.text}, who=who)
    else:
        edit.change(ws, "project", fname, add=[f.text], title=title, type_=typ, description=_describe(f.topic), who=who, heading=True)
    for old in rest:
        edit.change(ws, "project", old["file"], drop=[old["text"]], who=who, note=f"replaced by {fname}")
    for old in d.old if d.action != "add" else ():
        if old["held"]:                                    # no file says it any more
            st.let_go(old, None, who, d.reason)
    if d.action == "supersede":
        st.link_superseded(ws, "project", [o["id"] for o in d.old], f.text, d.reason)
    _keep_short(st, ws, fname, title, typ, _describe(f.topic))


def _keep_short(st: Any, ws: Path, fname: str, title: str, typ: str, description: str) -> None:
    """More than MAX_BULLETS lines: the least important, oldest ones move to ``<file>-older.md``. Nothing is lost."""
    from axon.memory import edit
    from axon.memory.store import Who
    mine = st.in_note(ws, "project", fname)
    if len(mine) <= MAX_BULLETS:
        return
    out = sorted(mine, key=lambda x: (x["pinned"], x["importance"], x["said_at"], x["id"]))[:len(mine) - MAX_BULLETS]
    for x in out:
        who = Who(x["origin"], x["trust"], "auto-capture", forgets=False, said_at=x["said_at"])
        older = fname.replace(".md", "-older.md")
        edit.change(ws, "project", fname, drop=[x["text"]], who=who, note=f"moved to {older}")
        edit.change(ws, "project", older, add=[x["text"]], title=f"{title} (older)", type_=typ, description=f"{description} (older)", who=who, heading=True,
                    note=f"moved from {fname}")


def _save_plain(ws: Path, facts: list[Fact]) -> list[Fact]:
    """Without the database (``AXON_MEMORY_STORE=files``): the files alone."""
    saved: list[Fact] = []
    by_topic: dict[str, list[Fact]] = {}
    for f in facts:
        by_topic.setdefault(f.topic, []).append(f)
    from axon.features import memory_history as mh
    for topic, items in by_topic.items():
        fname, title, typ = TOPICS[topic]
        path = mf.scope_dir(ws, "project") / fname
        for attempt in (0, 1):               # a hash conflict (edited elsewhere meanwhile): re-read once, then give up
            cur = mf.parse_memory(path, "project") if path.is_file() else None
            seen = mh.file_sha(path)
            head, bullets = _bullets(cur.body if cur else "")
            changed: list[Fact] = []
            for f in items:
                bullets, did = _merge(bullets, f.text)
                if did:
                    changed.append(f)
            if not changed:
                break
            body = ("\n".join(h for h in head if not h.startswith("# ")) + "\n\n" if any(not h.startswith("# ") for h in head) else "")
            body = f"# {title}\n\n" + body + "\n".join(f"- {b}" for b in bullets)
            try:
                with mh.writing_as("auto-capture"):
                    mf.write_memory(ws, "project", name=title, body=body, description=_describe(topic), type_=typ, file=fname,
                                    expected_sha=seen)
            except mh.Conflict:
                continue
            saved += changed
            break
    return saved


def _describe(topic: str) -> str:
    return {"preferences": "How the user likes to work", "conventions": "Rules and conventions to follow in this project",
            "commands": "How to build, test, lint and run this project", "facts": "Facts and decisions about this project"}[topic]


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "auto_memory", True)) and os.environ.get("AXON_DISABLE_AUTO_MEMORY", "") not in ("1", "true")


PATIENCE_S = 0.12                       # saving and recalling each wait this long: a quarter second per message together


def capture(ws: Path, text: str, settings: Any = None) -> list[Fact]:
    """The whole step: extract, save, return what was saved. Never raises. When something else is writing to memory, the
    facts are saved in the background as soon as it is free, and the person is told with a later message."""
    from axon.memory import store as ms
    facts: list[Fact] = []
    try:
        if settings is not None and not enabled(settings):
            return []
        facts = extract_facts(text)
        st = ms.get() if facts else None
        if st is None:
            return save_facts(Path(ws), facts) if facts else []
        with st.db.within(PATIENCE_S):
            return save_facts(Path(ws), facts)
    except ms.StoreBusy:
        threading.Thread(target=contextvars.copy_context().run, args=(_save_later, Path(ws), facts), name="axon-memory-later", daemon=True).start()
        return []
    except Exception:                    # saving a remark is never worth failing the turn for
        return []


def _save_later(ws: Path, facts: list[Fact]) -> None:
    from axon.memory import store as ms
    st = ms.get()
    if st is None:
        return
    try:
        st.sync(ws, 60.0, whole=True)
        if saved := save_facts(ws, facts):
            st.notices.append(saved_notice(saved))
    except OSError as e:
        st.notices.append(f"not saved: {facts[0].text[:80]} ({e})")


def saved_notice(facts: list[Fact]) -> str:
    """The one line shown for a capture: 'memory saved: <fact>' (+ how many more)."""
    if not facts:
        return ""
    first = facts[0]
    text = first.text[:100]
    if first.asks:
        text = f"not saved yet, it contradicts \"{first.replaced[:80]}\": {text} (/memory proposals)"
    elif first.replaced:
        text += f" (replaces: {first.replaced[:80]})"
    elif first.scope == "session":
        text += " (this chat only)"
    return text + (f" (+{len(facts) - 1} more)" if len(facts) > 1 else "")


STARTUP_CHARS = 6000


def startup_topics(ws: Path) -> list[tuple[Path, str]]:
    """The saved fact files (bullets only), in a fixed order, to put in the system prompt; at most STARTUP_CHARS in all."""
    out: list[tuple[Path, str]] = []
    used = 0
    for fname, _title, _typ in TOPICS.values():
        path = mf.scope_dir(ws, "project") / fname
        mem = mf.parse_memory(path, "project") if path.is_file() else None
        if mem is None:
            continue
        _head, bullets = _bullets(mem.body)
        if not bullets:
            continue
        text = f"{mem.name}:\n" + "\n".join(f"- {b}" for b in bullets)
        if used + len(text) > STARTUP_CHARS:
            break
        used += len(text)
        out.append((path, text))
    return out
