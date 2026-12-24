"""Which saved facts a prompt gets, within a fixed number of tokens, and why each one.

Two places. The *core* is in the system prompt from the start of a chat and stays the same during it: rules, preferences
and commands that always apply. :func:`recall` adds, to one message, the facts that fit what was asked. Candidates come
from two word indexes (stemmed words, and three-letter pieces for names and paths); a fact found by either stays."""
from __future__ import annotations

import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from axon.memory import text as tx
from axon.memory.store import LOG_DAYS, NOTE_SCOPES, Store, StoreUnavailable, _marks

CORE_TOKENS = 800
RECALL_TOKENS = 600
RECALL_FACTS = 8
RRF_K = 60                      # how little first place counts over tenth when the lists are joined
MAX_QUERY_WORDS = 32
FEW = 12                        # this many facts with one word in common are still about one thing
GROUP = 40                      # a word this few facts share (and at most a quarter of them all) names a subject
NARROW = {"task": 0, "session": 1, "project": 2, "repo": 3, "global": 4}


def tokens(text: str) -> int:
    from axon.agent.large_input import estimate_tokens
    return estimate_tokens(text) + 1                   # rounded up, so that many short lines do not add up to more


@dataclass
class Hit:
    fact: Any
    scope: str
    score: float
    why: str
    tokens: int = 0
    subject: bool = False       # it shares the subject's name: comes along while there is room


@dataclass
class Picked:
    hits: list[Hit] = field(default_factory=list)
    left_out: int = 0           # fitted the question, not the budget


def _rows(st: Store, table: str, query: str, ids: list[int], limit: int = 60) -> list[int]:
    try:
        return [r[0] for r in st.db.all(f"""SELECT {table}.rowid FROM {table} JOIN facts f ON f.id={table}.rowid WHERE {table} MATCH ? AND f.status='active' AND f.held<>'waits'
            AND f.scope_id IN ({_marks(ids)}) AND (f.valid_until IS NULL OR f.valid_until > ?) ORDER BY bm25({table}, 1.0, 0.3), {table}.rowid LIMIT ?""",
                                        (query, *ids, time.time(), limit))]
    except StoreUnavailable:                                 # a query the index cannot parse finds nothing; words are quoted, so this is rare
        return []


def _quoted(words: Iterable[str]) -> str:
    return " OR ".join('"' + w.replace('"', '""') + '"' for w in words)


def _parts(w: str) -> list[str]:
    """An identifier also counts by its parts: ``src/axon/loop.py`` -> loop, axon."""
    return [p for p in re.split(r"[^a-z0-9]+", w) if len(p) >= 3 and p not in tx._STOP] if tx.is_hard(w) else []


def recall(st: Store, ws: Path, query: str, *, session: str = "", task: str = "", exclude: Iterable[int] = (),
           budget: int = RECALL_TOKENS, limit: int = RECALL_FACTS, kinds: Iterable[str] = NOTE_SCOPES) -> Picked:
    """The facts that fit ``query``, best first. Nothing when only common words agree."""
    scopes = st.visible(ws, session, task, kinds)
    ids = list(scopes)
    words = list(dict.fromkeys(w for w in tx.words(query) if w not in tx._STOP and w not in tx._NEGATIVE and (len(w) > 1 or w.isdigit())))[:MAX_QUERY_WORDS]
    if not ids or not words:
        return Picked()
    asked = {w if tx.is_hard(w) else tx.stem(w) for w in words} | {tx.stem(p) for w in words for p in _parts(w)}
    lists: list[list[int]] = []
    if st.db.fts:
        lists.append(_rows(st, "facts_fts", _quoted([*words, *(p for w in words for p in _parts(w))]), ids))
        if st.db.trigram:
            lists.append(_rows(st, "facts_tri", _quoted(w for w in words if len(w) >= 4), ids) if any(len(w) >= 4 for w in words) else [])
        found = sorted(set().union(*lists))                       # at most the limit of both lists
        cand = {f["id"]: f for f in st.db.all(f"""SELECT f.*, d.file, d.title, d.type FROM facts f LEFT JOIN documents d ON d.id=f.doc_id
            WHERE f.id IN ({_marks(found)}) AND f.scope_id IN ({_marks(ids)}) AND f.status='active'""", [*found, *ids])} if found else {}
    else:
        cand = {f["id"]: f for f in st.facts(ids)}
    total = max(1, st.db.one(f"SELECT COUNT(*) FROM facts WHERE status='active' AND scope_id IN ({_marks(ids)})", ids)[0])     # type: ignore[index]
    has: dict[int, set[str]] = {}
    says: dict[int, set[str]] = {}
    for i, f in cand.items():
        own = tx.words(f"{f['text']} {f['title'] or ''}")
        stems = {w if tx.is_hard(w) else tx.stem(w) for w in own} | {tx.stem(p) for w in own for p in _parts(w)}
        has[i], says[i] = asked & stems, stems - tx._STOP
    seen = {w: sum(1 for m in has.values() if w in m) for w in asked}
    weight = {w: math.log(1 + total / n) if n else 0.0 for w, n in seen.items()}
    if not st.db.fts:
        lists.append(sorted((i for i in cand if has[i]), key=lambda i: (-sum(weight[w] for w in has[i]), i))[:60])
    rrf: dict[int, float] = {}
    for one in lists:
        for rank, i in enumerate(one):
            rrf[i] = rrf.get(i, 0.0) + 1.0 / (RRF_K + rank + 1)
    skip, rare = set(exclude) | set(st.out_of_sight(ws)), min(FEW, max(3, total // 10))      # one shared word is enough only when few facts have it
    # Asked in other words, only the subject's name may match and nothing says which of its facts is meant: they all come,
    # best first, as far as the budget goes.
    named = {w for w, n in seen.items() if 1 < n <= GROUP and 4 * n <= total and _is_subject(w, [says[i] for i in has if w in has[i]])}
    hits: list[Hit] = []
    for i, s in rrf.items():
        got = has.get(i, set())
        if i in skip or not (len(got) >= 2 or got & named or any(seen[w] <= rare or tx.is_hard(w) for w in got)):
            continue
        f = cand[i]
        s = s * (1 + sum(weight[w] for w in got) / (sum(weight.values()) or 1)) * (1 + 0.1 * f["importance"] + 0.2 * f["pinned"] + 0.1 * f["trust"])
        hits.append(Hit(f, scopes[f["scope_id"]], round(s, 6), "matches " + ", ".join(sorted(w for w in map(str, _shown(words, got)))), subject=bool(got & named)))
    hits.sort(key=lambda h: (-h.score, h.fact["id"]))
    return _pack(_narrowest(hits), budget, limit)


def _is_subject(word: str, facts: list[set[str]]) -> bool:
    """A word that brings the same other words with it nearly every time is part of one repeated sentence, not a subject."""
    often = Counter(w for f in facts for w in f if w != word)
    return sum(n >= 0.8 * len(facts) for n in often.values()) < 2


def _shown(words: list[str], got: set[str]) -> list[str]:
    return [w for w in words if (w if tx.is_hard(w) else tx.stem(w)) in got or any(tx.stem(p) in got for p in _parts(w))][:6]


def _narrowest(hits: list[Hit]) -> list[Hit]:
    """Where two scopes give the same thing a value, the narrower one counts: this chat, then the project, then everywhere."""
    out: list[Hit] = []
    claims = {h.fact["id"]: tx.claim(h.fact["text"]) for h in hits}
    for h in hits:
        if not any(NARROW[o.scope] < NARROW[h.scope] and (tx.contradicts(claims[o.fact["id"]], claims[h.fact["id"]])
                                                              or tx.may_replace(claims[o.fact["id"]], claims[h.fact["id"]]) or o.fact["norm"] == h.fact["norm"])
                   for o in hits):
            out.append(h)
    return out


def _pack(hits: list[Hit], budget: int, limit: int) -> Picked:
    """The best ``limit`` hits inside ``budget`` tokens. A few that fit for exactly the same words as the last one stay with
    it, and so do the facts of a named subject, still inside the budget: nothing says which of them is meant."""
    out, used = Picked(), 0
    for h in hits:
        h.tokens = tokens(line(h.fact["text"]))
        full = not h.subject and len(out.hits) >= limit and (len(out.hits) >= max(limit, FEW) or h.why != out.hits[-1].why)
        if full or used + h.tokens > budget:
            out.left_out += 1
            continue
        used += h.tokens
        out.hits.append(h)
    return out


def line(text: str) -> str:
    return "- " + tx.one_line(text)


# ─── the core ───────────────────────────────────────────────────────────────

_ALWAYS_USEFUL = {"conventions": 3.0, "commands": 2.5, "preferences": 2.5, "facts": 1.0}


def core(st: Store, scope_ids: Iterable[int], budget: int = CORE_TOKENS) -> Picked:
    """The facts every prompt of a chat carries: pinned ones first, then rules, commands and preferences, then the rest."""
    now = time.time()
    hits = []
    for f in st.facts(scope_ids):
        age = max(0.0, now - max(f["said_at"], f["last_used"] or 0)) / 86400
        s = 100.0 * f["pinned"] + _ALWAYS_USEFUL.get(f["topic"], 1.0) * (0.5 + f["trust"] / 2) + f["importance"] + 0.5 / (1 + age / 30)
        why = "pinned" if f["pinned"] else {"conventions": "a rule", "commands": "a command", "preferences": "a preference"}.get(f["topic"], "important or recent")
        hits.append(Hit(f, "", round(s, 4), why))
    hits.sort(key=lambda h: (-h.score, h.fact["id"]))
    return _pack(hits, budget, 10_000)


# ─── what was used ──────────────────────────────────────────────────────────

def log(st: Store, session: str, picked: Picked) -> None:
    now = time.time()
    with st.db.tx() as c:
        turn = 1 + (st.db.one("SELECT COALESCE(MAX(turn),0) FROM retrieval_log WHERE session=?", (session,)) or [0])[0]
        for rank, h in enumerate(picked.hits, 1):
            c.execute("INSERT INTO retrieval_log(session, turn, fact_id, rank, score, why, tokens, ts) VALUES(?,?,?,?,?,?,?,?)",
                      (session, turn, h.fact["id"], rank, h.score, h.why, h.tokens, now))
            c.execute("UPDATE facts SET last_used=?, uses=uses+1 WHERE id=?", (now, h.fact["id"]))
        c.execute("DELETE FROM retrieval_log WHERE ts<?", (now - LOG_DAYS * 86400,))


def used(st: Store, ws: Path, session: str, turns: int = 5) -> list[Any]:
    """What the last few messages of this chat were given: turn, rank, reason, tokens, text."""
    ids = list(st.visible(ws, session))
    if not ids:
        return []
    return st.db.all(f"""SELECT l.*, f.text, f.origin, f.trust, d.file FROM retrieval_log l JOIN facts f ON f.id=l.fact_id LEFT JOIN documents d ON d.id=f.doc_id
        WHERE l.session=? AND f.scope_id IN ({_marks(ids)}) AND l.turn > (SELECT COALESCE(MAX(turn),0) FROM retrieval_log WHERE session=?)-? ORDER BY l.turn DESC, l.rank""",
                     [session, *ids, session, turns])
