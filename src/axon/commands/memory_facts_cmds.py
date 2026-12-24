"""/memory proposals | accept | reject | pin | unpin | repo | forget --purge, and what the last messages were given."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from axon.commands.common import confirm, err, header, info, is_tty, ok, usage, ws_of
from axon.ui.theme import DARK_SLATE, RST, SLATE, WHITE

FACTS_USAGE = """/memory proposals              changes that wait for you (from a dream or a changed file, or contradicting your own notes)
/memory accept <n|all>        make a proposed change   /memory reject <n|all>   drop it
/memory pin <text>            always give this fact to the model   /memory unpin <text>
/memory repo [on|off]         give the model the notes this repository brings along
/memory forget <text> --purge   erase it for good: notes, versions, trash and every copy Axon keeps (asks first)"""

_SUBS = ("proposals", "accept", "reject", "pin", "unpin", "repo")


def _reload(agent: Any) -> None:
    getattr(agent, "reload_memory", lambda: None)()


def handle_facts_command(agent: Any, sub: str, rest: str) -> bool:
    """True when it was one of these commands."""
    purge = sub == "forget" and "--purge" in rest.split()
    if sub not in _SUBS and not purge:
        return False
    if sub == "repo" and rest not in ("", "on", "off"):
        return False
    from axon.memory import store as ms
    ws, st = ws_of(agent), ms.get()
    if st is None:
        err(f"This needs the memory database: {ms.why_off()}")
        return True
    try:
        st.sync(ws, whole=purge)
        if purge:
            _purge(agent, st, ws, rest)
        elif sub == "repo":
            if rest:
                st.set_repo(ws, rest == "on")
                _reload(agent)
            ok(f"Notes from this repository are {'given to the model, marked as information' if st.repo_on(ws) else 'not given to the model'}.")
        elif sub in ("pin", "unpin"):
            _pin(agent, st, ws, rest, sub == "pin")
        else:
            _proposals(agent, st, ws, sub, rest)
    except OSError as e:
        err(str(e))
    return True


def _pin(agent: Any, st: Any, ws: Any, rest: str, on: bool) -> None:
    from axon.memory import text as tx
    if not rest:
        usage(FACTS_USAGE)
        return
    scopes = st.visible(ws)
    hits = [f for f in st.facts(scopes) if tx.norm(rest) and tx.norm(rest) in f["norm"]]
    if len(hits) != 1:
        err(f"{len(hits)} saved facts contain that. Use words that only one has." if hits else "No saved fact contains that.")
        return
    st.pin(hits[0]["id"], scopes, on)
    _reload(agent)
    ok(f"{'Pinned' if on else 'Unpinned'}: {tx.one_line(hits[0]['text'])[:120]}")


def _from(batch: str) -> str:
    return " · you typed it" if not batch else " · the file was changed" if batch == "file" else f" · dream {batch}"


def _proposals(agent: Any, st: Any, ws: Any, sub: str, rest: str) -> None:
    from axon.memory import proposals as pr
    todo = st.proposals(ws)
    if sub == "proposals":
        header("Memory proposals", f"{len(todo)} waiting; nothing changes until you accept it")
        for p in todo:
            print(f"    {WHITE}{p['id']}{RST} {pr.describe(p)}")
            print(f"        {DARK_SLATE}{p['reason']} · {p['file'] or 'new note'}{_from(p['batch'])}{RST}")
        if todo:
            print(f"\n    {SLATE}/memory accept <n|all> · /memory reject <n|all>{RST}\n")
        return
    want = [p["id"] for p in todo] if rest == "all" else [int(w) for w in rest.split() if w.isdigit()]
    if not want:
        usage(FACTS_USAGE) if rest != "all" else info("No proposals are waiting.")
        return
    for pid in want:
        try:
            ok(("Accepted. " if sub == "accept" else "Rejected. ") + (pr.accept if sub == "accept" else pr.reject)(st, ws, pid))
        except ValueError as e:
            err(str(e))
    _reload(agent)


def _purge(agent: Any, st: Any, ws: Any, rest: str) -> None:
    from axon.features import memory_hub as hub
    from axon.memory import purge
    words = rest.split()
    yes = "--yes" in words or "-y" in words
    needle = " ".join(w for w in words if w not in ("--purge", "--yes", "-y"))
    facts = purge.matches(st, ws, needle)
    plain = {str(st.folder(ws, k).resolve()) for k in ("global", "project", "repo") if st.plain(ws, k)}
    lines = [h for h in hub.forget_matches(ws, needle) if h["key"] in hub.FILE_KEYS or str(Path(h["path"]).resolve().parent) in plain]
    for p in purge.unread(st, ws):
        info(f"The notes in {p} are not in the memory database. They are searched as they are now; what they said before is not known.")
    if not facts and not lines:
        info("Nothing that was searched contains that.")
        return
    for f in facts[:12]:
        print(f"    {DARK_SLATE}{f['scope']:<8}{RST} {WHITE}{f['text'].splitlines()[0][:100]}{RST} {DARK_SLATE}{f['status']}{RST}")
    for h in lines[:12]:
        print(f"    {DARK_SLATE}{hub.LABELS.get(h['key'], h['key']):<8}{RST} {WHITE}{h['line'][:100]}{RST}")
    n = len(facts) + len(lines)
    if not yes and (not is_tty() or not confirm(f"Erase {'this' if n == 1 else f'these {n}'} for good, with every version, everything it replaced and every copy? This cannot be undone.", default=False)):
        info("Nothing erased." + ("" if is_tty() else " Add --yes to erase without a question."))
        return
    if lines:
        hub.forget(ws, lines)
    rep = purge.erase(st, ws, [f["id"] for f in facts], [hub._clean_line(h["line"]) for h in lines])
    _reload(agent)
    out = rep.lines()
    (ok if rep.complete else err)(out[0] if rep.complete else "Not everything could be erased.")
    for ln in out[1 if rep.complete else 0:]:
        print(f"    {SLATE}{ln}{RST}")


def print_used(agent: Any) -> None:
    """For ``/memory why``: the saved facts that went with this chat's last messages, and why."""
    from axon.memory import chat, retrieve
    from axon.memory import store as ms
    from axon.memory import text as tx
    st = ms.get()
    rows = retrieve.used(st, ws_of(agent), chat._session(agent)) if st is not None and agent is not None else []
    if not rows:
        return
    print(f"\n    {WHITE}Given with your last messages{RST}")
    for r in rows[:20]:
        print(f"    {SLATE}{tx.one_line(r['text'])[:100]}{RST}\n      {DARK_SLATE}{r['why']} · {r['file'] or 'this chat only'} · ~{r['tokens']} tok{RST}")


def print_state(ws: Any) -> None:
    """For ``/memory doctor``."""
    from axon.memory import store as ms
    st = ms.get()
    if st is None:
        print(f"    {SLATE}Memory database: not in use ({ms.why_off()}). Notes work as plain files.{RST}")
        return
    st.sync(ws)
    s = st.state(ws)
    print(f"    {SLATE}Memory database: {s['active']} facts, {s['superseded']} replaced, {s['open_proposals']} proposals waiting{RST}")
    for p in s["problems"]:
        print(f"    {WHITE}Not read in, used as plain files:{RST} {SLATE}{p}{RST}")
    if s["reading"]:
        print(f"    {SLATE}Still being read in: {', '.join(s['reading'])}. Until then these notes work as plain files.{RST}")
    for b in s["backups"][:3]:
        print(f"    {DARK_SLATE}Copy of the notes from before the database: {b}{RST}")
