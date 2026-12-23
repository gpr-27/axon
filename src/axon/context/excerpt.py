"""Short views of long texts that keep what matters: the start, the end and the lines that report an error."""
from __future__ import annotations

import re

_ERROR = re.compile(r"\b(?:error|errors|exception|traceback|fail|failed|failure|failures|fatal|panic|denied|refused|not found|"
                    r"undefined|cannot|can't|segfault|aborted|timed out)\b|\b\w*(?:Error|Exception)\b|^E\s|\bassert\b", re.I)
# Every match of _ERROR except "E " at the start of a line contains one of these: a plain search for them is far cheaper.
_STEMS = ("error", "exception", "traceback", "fail", "fatal", "panic", "denied", "refused", "not found", "undefined", "cannot",
          "can't", "segfault", "aborted", "timed out", "assert")
_REQUIREMENT = re.compile(r"\b(?:never|always|must|mustn't|do not|don't|dont|cannot|can't|only|avoid|make sure|ensure|required|"
                          r"important|without|should|shouldn't|no longer)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def error_lines(text: str, limit: int, max_line: int = 300) -> str:
    """Lines that report an error, first and last ones first, within *limit* characters and in their original order."""
    low = text.lower()
    stems = [s for s in _STEMS if s in low]
    hits = [ln.rstrip()[:max_line] for ln in text.splitlines()
            if (ln[:1] in "Ee" or any(s in ln.lower() for s in stems)) and _ERROR.search(ln[:2000])]
    if not hits:
        return ""
    order: list[int] = []
    lo, hi = 0, len(hits) - 1
    while lo <= hi:                       # the first error is usually the cause, the last one the verdict
        order.append(lo)
        if hi != lo:
            order.append(hi)
        lo, hi = lo + 1, hi - 1
    kept: set[int] = set()
    room = limit
    for i in order:
        if len(hits[i]) + 1 > room:
            break
        kept.add(i)
        room -= len(hits[i]) + 1
    return "\n".join(hits[i] for i in sorted(kept))


def excerpt(text: str, head: int = 1200, tail: int = 1500, errors: int = 900) -> str:
    """*text* whole when it is short, else its first and last characters word for word, with the error lines of the
    part left out between them."""
    if len(text) <= head + tail + errors:
        return text
    middle = text[head:len(text) - tail]
    lines = error_lines(middle, errors)
    note = f"[... {len(middle):,} characters left out" + ("; error lines from that part:" if lines else "") + " ...]"
    return f"{text[:head]}\n{note}\n" + (f"{lines}\n[... end of the error lines ...]\n" if lines else "") + text[-tail:]


def has_requirement(text: str) -> bool:
    return _REQUIREMENT.search(text) is not None


def requirement_lines(text: str, limit: int = 2000, max_line: int = 400) -> str:
    """The sentences of a long user message that read like a rule ("never", "must", "do not"), word for word."""
    out: list[str] = []
    room = limit
    for part in _SENTENCE.split(text):
        part = part.strip()
        if not part or len(part) > max_line or not _REQUIREMENT.search(part) or part in out:
            continue
        if len(part) + 1 > room:
            break
        out.append(part)
        room -= len(part) + 1
    return "\n".join(out)
