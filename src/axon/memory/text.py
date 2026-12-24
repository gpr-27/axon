"""Statements in Markdown, and what two statements say about each other: same, fuller, contradicting. Pure functions, no model.

Two comparisons, for two purposes. :func:`norm` is identity: what is forgotten, erased or already there is decided with it,
and it keeps every sign that carries meaning (C, C++ and C#; -1 and 1; vowel signs; emoji). :func:`key` is a bag of word
stems for finding things; nothing is deleted or replaced because of it alone.

A statement replaces another only when both give one thing a value ("the api port is X", "the test command is X") under the
same conditions, when one names what the other chose as rejected ("spaces, not tabs"), or when both say the same with and
without a "never". When that is not certain, both stay."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# ─── Markdown -> statements ─────────────────────────────────────────────────

_BULLET = re.compile(r"^(\s{0,3})(?:[-*+]|\d{1,3}[.)])\s+(?=\S)")
_FENCE = re.compile(r"^\s*(```|~~~)")


@dataclass
class Unit:
    """One statement of a note: a bullet with its continuation lines, or a paragraph."""
    text: str
    first: int                 # line numbers in the note's text, last included
    last: int
    bullet: bool


def units(body: str) -> list[Unit]:
    out: list[Unit] = []
    cur: list[str] = []
    start, bullet, fence = 0, False, False

    def close(end: int) -> None:
        nonlocal cur
        text = "\n".join(cur).strip()
        if text and not re.fullmatch(r"[-*_=\s]+", text):
            out.append(Unit(text, start, end, bullet))
        cur = []

    for i, line in enumerate(body.splitlines()):
        if fence:
            cur.append(line)
            fence = not _FENCE.match(line)
            continue
        m = _BULLET.match(line)
        if _FENCE.match(line):
            if not cur:
                start, bullet = i, False
            cur.append(line)
            fence = True
        elif not line.strip():
            close(i - 1)
        elif m:
            close(i - 1)
            start, bullet = i, True
            cur = [line[m.end():]]
        elif re.match(r"^#{1,6}\s", line):
            close(i - 1)
        else:
            if not cur:
                start, bullet = i, False
            cur.append(line.strip() if bullet else line)
    close(len(body.splitlines()) - 1)
    return out


def drop_units(body: str, wanted: set[str]) -> tuple[str, int]:
    """The text without the statements whose :func:`norm` is in ``wanted``, and how many were removed."""
    lines = body.splitlines()
    gone = [u for u in units(body) if norm(u.text) in wanted]
    for u in reversed(gone):
        del lines[u.first:u.last + 1]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n"), len(gone)


def one_line(text: str) -> str:
    return " ".join(str(text or "").split())


# ─── words ──────────────────────────────────────────────────────────────────

_WORD = re.compile(r"[^\W_](?:[\w./:@#+%-]*[\w#+%])?|[~/.][\w./-]*\w")
_STOP = frozenset("""a an the this that these those it its is are was were be been being am do does did done have has had having
i me my mine we us our ours you your yours he she they them their theirs his her of in on at to for from by with within into onto as and or but if
then than so also just very really please always ever usually only there here which who whom whose what when where why how can could should would
will shall may might must remember note keep mind sure make forget about any all each every some such own up out via using project repo repository codebase""".split())
_NEGATIVE = frozenset(["never", "not", "dont", "doesnt", "didnt", "cannot", "cant", "wont", "shouldnt", "mustnt", "avoid", "stop", "no", "without", "nor", "neither", "longer", "isnt", "arent"])
_NEG_RX = re.compile(r"\b(?:never|do not|does not|should not|must not|may not|cannot|avoid|no longer|stop|not to|is not|are not|will not|(?:do|does|did|ca|wo|should|must|is|are)n[o']?t)\b", re.I)
_USE = frozenset(["use", "prefer", "choose", "pick", "like", "write", "run"])


def _plain(text: str) -> str:
    return re.sub(r"[\u2018\u2019]", "'", text or "").replace("\u201c", '"').replace("\u201d", '"')


def norm(text: str) -> str:
    """Identity: two texts are one statement when this is equal. Only layout and letter case are ignored."""
    return " ".join(unicodedata.normalize("NFC", unicodedata.normalize("NFC", text or "").casefold()).split())


_SEPARATORS = frozenset("- \u2013 \u2014 * . , : ; | \u00b7 \u2022".split())
_FILLER = frozenset("a an the please really very just also so always that is are be do does did remember note sure".split())
_DENIES = frozenset("never dont doesnt didnt cannot cant wont shouldnt mustnt isnt arent not".split())


def atoms(text: str) -> list[str]:
    """The words as written, without quotes, emphasis and closing punctuation around them. ``C++``, ``-1``, ``>`` and an
    emoji are words here."""
    out = []
    for raw in norm(_plain(text)).split():
        w = raw
        for _ in range(3):
            w = w.strip("\"'`*").rstrip(".,;:!?")
            w = w.lstrip("([{") if w.count("(") + w.count("[") + w.count("{") > w.count(")") + w.count("]") + w.count("}") else w
            w = w.rstrip(")]}") if w.count(")") + w.count("]") + w.count("}") > w.count("(") + w.count("[") + w.count("{") else w
        if w or raw not in _SEPARATORS and not re.fullmatch(r"[\"'`*.,;:!?()\[\]{}]+", raw):
            if w not in _SEPARATORS:
                out.append(w or raw)
    return out


def said(text: str) -> tuple[str, ...]:
    """What a statement says, word for word and in order, without filler and "never": equal for "Always use uv." and "use uv"."""
    return tuple(stem(w) for a in atoms(text) if (w := a.replace("'", "")) not in _FILLER and w not in _DENIES)


def stem(w: str) -> str:
    if not w.isalpha() or len(w) < 4 or not w.isascii():
        return w
    for end, put, least in (("ies", "y", 3), ("sses", "ss", 2), ("ing", "", 4), ("edly", "", 4), ("ed", "", 3), ("es", "e", 3), ("s", "", 3)):
        if w.endswith(end) and len(w) - len(end) >= least and not (end == "s" and w[-2] in "su"):
            w = w[: len(w) - len(end)] + put
            break
    if len(w) > 4 and w[-1] == w[-2] and w[-1] not in "ls":
        w = w[:-1]
    return w[:-1] if len(w) > 3 and w.endswith("e") else w


def words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(re.sub(r"(?i)'s\b", "", _plain(text)).replace("'", ""))]


def is_hard(w: str) -> bool:
    """A value, not a word: a number, version, path, address, identifier or a name such as C++. Two statements that differ
    in one differ."""
    return bool(re.search(r"\d", w) or re.search(r"\w[./:@#]\w|^[~/.]|\w[+#]+$", w))


def key(text: str) -> frozenset[str]:
    """The words that carry the meaning, stemmed; without filler, negations and list punctuation."""
    return frozenset(w if is_hard(w) else stem(w) for w in words(text) if w not in _STOP and w not in _NEGATIVE)


def marks(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """What a reworded copy of a statement is recognised by: its words, and those of them that are values."""
    if len(text) > 10 * LOOKED_AT:
        return frozenset([norm(text)]), frozenset()             # a document is only recognised as a whole
    w = said(text)
    own = frozenset(x for x in w if x not in _STOP) or frozenset(w)
    return own, frozenset(x for x in own if is_hard(x))


def polarity(text: str) -> int:
    """-1 for a statement that forbids or denies; "X, not Y" and "never mind" style contrasts count as positive."""
    t = _CONTRAST.sub("", _plain(text))
    return -1 if _NEG_RX.search(t) else 1


# ─── what a statement claims ────────────────────────────────────────────────

_CONTRAST = re.compile(r"(?i)(?<!\bdo)(?<!\bis)(?<!\bare)(?<!does)(?<!must)(?<!should)(?<!\bmay)(?<!will)(?<!\bif)[,;]?\s+(?:and\s+not|but\s+not|not|instead\s+of|rather\s+than|over|as\s+opposed\s+to)\s+(?P<no>[\w./@#+-]+(?:\s+[\w./@#+-]+){0,2}?)\s*(?=$|[.,;!]|\b(?:for|in|on|when|because|as|to)\b)")
_MOVED = re.compile(r"(?i)\b(?:moved|switched|migrated|changed|went)\s+(?:\w+\s+){0,2}?from\s+(?P<no>[\w./@#+-]+(?:\s[\w./@#+-]+)?)\s+to\s+(?P<yes>[\w./@#+-]+)")
_COMMAND = re.compile(r"(?i)\b(?P<what>tests?|unit tests|integration tests|builds?|lint(?:er)?|format(?:ter)?|type ?check(?:er)?|deploy|release|start|dev|run)\s+(?:command|script)\s+(?:is|are)\s+(?P<v>.+)$"
                      r"|\b(?:run|start)\s+(?:the\s+)?(?P<what2>(?:\w+\s+){0,2}?(?:tests?|build|lint(?:er)?|app|server|formatter|type ?checker))\s+(?:with|using|via)\s+(?P<v2>.+)$"
                      r"|\b(?P<what3>(?:\w+\s+){0,2}?tests|builds?|linter)\s+(?:are|is|runs?)\s+(?:run\s+)?(?:with|via|using)\s+(?P<v3>.+)$"
                      r"|^(?:we\s+|i\s+)?(?:always\s+)?(?P<what4>deploy|release|ship|build|lint|format)\s+(?:(?P<obj>(?:\w+\s+){0,4}?))?(?:with|via|using)\s+(?P<v4>.+)$")
# Under which conditions something holds. Two statements with different ones can both be true.
_WHEN = r"(?:on|in|for|at|during|when|while|if|unless|except|only|until|after|before|under|inside|outside|per|locally|remotely|by\s+default|sometimes|usually|temporarily)\b"
_QUAL = re.compile(rf"(?i)(?:^|[\s,(]+)(?P<q>{_WHEN}.*?)(?=[\s,(]+{_WHEN}|[,;)]|$)")
_FOR = re.compile(r"(?i)\b(?:use|uses|using|chose|choose|picked|selected|to|on)\s+(?P<v>[\w./@#+-]+(?:\s[\w./@#+-]+)?)\s+(?:for|as)\s+(?P<what>[\w -]{3,60}?)(?=$|[.,;(])")
_ATTR = ("port|url|uri|host|hostname|address|domain|endpoint|command|version|branch|name|path|folder|directory|database|region|timezone|time zone|language|license|licence"
         "|owner|contact|lead|limit|timeout|length|width|size|style|manager|registry|framework|deadline|day|schedule|theme|model|provider|editor|shell|key|currency|locale|colou?r|prefix|encoding|colour")
_IS = re.compile(rf"(?i)^(?:\W*(?:and|so|also)\s+)?(?:(?:the|our|my|its|this)\s+)?(?P<what>(?:[\w./-]+\s+){{0,5}}?(?:{_ATTR}))\s+(?:for\s+(?P<for>[\w ./-]{{2,40}}?)\s+)?(?:is|are|=|should be|must be)\s+(?:now\s+|called\s+|named\s+|set to\s+)?(?P<v>.+)$")
_AT = re.compile(r"(?i)^(?:(?:the|our|my|this)\s+)?(?P<what>(?:[\w./-]+\s+){0,5}?[\w./-]+)\s+(?P<rel>lives?\s+(?:at|in|on|under)|(?:is|are)\s+(?:located|hosted|deployed|stored)\s+(?:at|in|on|under)"
                 r"|(?:runs?|listens?)\s+on|is\s+(?:written|built)\s+(?:in|with))\s+(?P<v>.+)$")

_REL = (("live|locat", "lives"), ("host|deploy", "hosted"), ("stor", "stored"), ("run|listen", "runs"), ("writ|buil", "made"))


@dataclass(frozen=True)
class Claim:
    text: str
    norm: str
    said: tuple[str, ...]
    key: frozenset[str]
    polarity: int
    slot: str = ""
    value: frozenset[str] = frozenset()
    when: frozenset[str] = frozenset()         # the conditions it holds under
    rejects: frozenset[str] = frozenset()


def _conditions(text: str) -> tuple[str, frozenset[str]]:
    """The text without its conditions ("in production", "for iOS", "locally"), and those. What is in backticks is one word."""
    hidden = re.sub(r"`[^`]*`", lambda m: re.sub(r"\s", "\x00", m.group()), text)
    found = [" ".join(said(m.group("q").replace("\x00", " "))) for m in _QUAL.finditer(hidden)]
    return _QUAL.sub(" ", hidden).replace("\x00", " ").strip(" ,;()"), frozenset(q for q in found if q)


_SAME_JOB = {"ship": "deploy", "releas": "deploy", "linter": "lint", "formatter": "format"}


def _slot(text: str) -> tuple[str, str, frozenset[str]]:
    """What the statement gives a value, the value, and under which conditions. "~" before a slot: it may have several values
    at once ("use X for tests"), so another one is a question, not a correction."""
    t = one_line(_plain(text)).rstrip(".! ")
    if m := _COMMAND.search(t):
        what = next(m.group(g) for g in ("what", "what2", "what3", "what4") if m.group(g))
        value, when = _conditions(next(m.group(g) for g in ("v", "v2", "v3", "v4") if m.group(g)))
        before, when_before = _conditions(t[:m.start()])
        named = key(f"{before} {what} {m.group('obj') or ''}") - {"run", "start"} | ({"run"} if what.lower() in ("run", "start") else frozenset())
        return "cmd:" + " ".join(sorted(_SAME_JOB.get(w, w) for w in named)), value, when | when_before
    if m := _IS.match(t):
        what = " ".join(sorted(key(m.group("what")) | key(m.group("for") or "")))
        value, when = _conditions(m.group("v"))
        rel = "called:" if re.search(r"(?i)\b(called|named)\s+$", t[:m.start("v")]) else "is:"     # a name, and not the same as "is protected"
        return (rel + what if what else ""), value, when
    if m := _AT.match(t):
        rel = next(name for start, name in _REL if re.search(start, m.group("rel"), re.I))
        what = " ".join(sorted(key(m.group("what"))))
        value, when = _conditions(m.group("v"))
        several = rel == "runs" and not re.match(r"(?i)port\b", m.group("v"))           # one thing runs on several systems, on one port
        return (f"{'~' if several else ''}{rel}:{what}" if what else ""), value, when
    if (m := _FOR.search(t)) and polarity(t) > 0:
        what = " ".join(sorted(key(m.group("what"))))
        _rest, when = _conditions(t[:m.start()] + " " + t[m.end():])
        return ("~for:" + what if what else ""), m.group("v"), when
    return "", "", frozenset()


LOOKED_AT = 2000                               # characters: a longer text is a document, its start says what it is about


def claim(text: str) -> Claim:
    t = one_line(text)
    short = t[:LOOKED_AT]
    rejects = frozenset().union(*(key(m.group("no")) for rx in (_CONTRAST, _MOVED) for m in rx.finditer(_plain(short))))
    positive = _CONTRAST.sub(" ", _plain(short)).strip() if rejects else short
    slot, value, when = _slot(positive)
    whole = norm(t)
    return Claim(t, whole, said(t) if len(t) <= LOOKED_AT else (whole,), key(positive) or key(short), polarity(short), slot, frozenset(said(value)),
                 when if slot else _conditions(positive)[1], rejects)


def alike(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


_REASON = re.compile(r"(?i)^[\s,;:(\u2013\u2014-]*(?:because|since|so that|as it|that way|the reason)\b")


def _adds_a_reason(longer: str, shorter: str) -> bool:
    base = shorter.rstrip(".! ")
    return bool(base) and longer.startswith(base) and bool(_REASON.match(longer[len(base):]))


def same(new: Claim, old: Claim) -> str:
    """'known': ``old`` already says it. 'fuller': ``new`` says the same and gives a reason. '' otherwise: a statement with
    another condition or one more word can mean something else ("never deploy", "never deploy on Fridays")."""
    if not new.norm or not old.norm:
        return ""
    if new.norm == old.norm or (new.said and new.said == old.said and new.polarity == old.polarity):
        return "known"
    if _adds_a_reason(old.norm, new.norm):
        return "known"
    return "fuller" if _adds_a_reason(new.norm, old.norm) else ""


def contradicts(new: Claim, old: Claim) -> str:
    """Why ``new`` replaces ``old`` ('' when both can be true)."""
    if new.norm == old.norm or not new.said or not old.said:
        return ""
    if new.polarity != old.polarity:
        if "no longer" in new.text.lower() and new.key <= old.key and (not new.when or new.when == old.when):
            return "no longer true"
        return "says the opposite" if new.said == old.said else ""
    if new.when != old.when:
        return ""
    if new.slot and new.slot == old.slot and new.slot[0] != "~" and _differ(new, old):
        return "a new value for the same thing"
    if new.rejects and new.polarity > 0:
        chosen = old.key - _USE - new.key
        if chosen and chosen <= new.rejects:
            return "names it as no longer used"
        if old.rejects and old.rejects <= new.key and new.rejects <= old.key:
            return "prefers the other one"
    return ""


def _differ(new: Claim, old: Claim) -> bool:
    return bool(new.value and old.value and not (new.value <= old.value or old.value <= new.value))


def may_replace(new: Claim, old: Claim) -> str:
    """Both may be true, and perhaps the older one is out of date: worth a question ('' when it is not)."""
    if new.slot[:1] == "~" and new.slot == old.slot and new.when == old.when and new.polarity == old.polarity and _differ(new, old):
        return "both give a value for the same thing"
    return ""
