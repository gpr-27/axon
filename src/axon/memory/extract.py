"""Which of the things a person types are worth keeping. Only typed text ever comes here (see ``Agent.run_turn``).

Patterns only: free, offline, instant, and tuned to miss a fact rather than to save a passing remark. Most sentences that
start with a verb are the work of this moment ("use the second approach", "keep the old function"), so such a one is only
kept when its own words say that it holds in general, and never when it is about one particular thing."""
from __future__ import annotations

import re
from dataclasses import dataclass

from axon.memory import text as tx

MAX_FACT_CHARS = 220
MIN_FACT_CHARS = 8
MAX_PER_TURN = 3
MAX_PROMPT_CHARS = 2000


@dataclass(frozen=True)
class Fact:
    text: str
    topic: str                       # preferences | conventions | commands | facts
    explicit: bool = False           # "remember that ..."
    scope: str = "project"           # project | session ("for this chat")
    quote: str = ""
    replaced: str = ""               # what it took the place of, once saved
    asks: bool = False               # it contradicts something better trusted: waits for the person as a proposal


_LEAD = re.compile(r"^(?:(?:ok|okay|so|also|and|btw|by the way|hey|please)[, ]+)+", re.I)
_REMEMBER = re.compile(r"^(?:remember|note|keep in mind|fyi|don'?t forget)(?:\s+that|\s+to)?\s*[:,-]?\s+(?!when\b|how\b|why\b|what\b|the time\b|thing\b|last\b|me\b|you\b)(.+)$", re.I)
_CODEISH = re.compile(r"```|^\s{4,}\S|^\s*(?:def|class|import|from|function|const|let|var|\$)\s", re.M)
_CHAT_ONLY = re.compile(r"(?i)[,;]?\s*\b(?:for|in|during) (?:this|the current) (?:session|chat|conversation)(?: only)?[,;]?\s*")
_ASKS = re.compile(r"^(?:can|could|would|will|should|shall|may|how|what|why|where|when|who|whose|which|is|are|does|do (?:you|we|i|they)|did|has|have you|don'?t you|isn'?t|aren'?t|let'?s|try|go|show|explain|check|look|help|tell|give)\b", re.I)
# True only now, said by somebody else, or not sure: whatever else the sentence matches, it is not kept.
_PASSING = re.compile(
    r"(?i)\b(?:right now|at the moment|today|tonight|tomorrow|yesterday|this (?:time|morning|week|afternoon|evening|month|one|file|branch|step|error|test|message|part)|that one|for now|currently|"
    r"at present|still|again|yet|already|just|next (?:step|week|monday|tuesday|wednesday|thursday|friday|sprint)|last (?:time|week|night|month|commit|change)|(?:first|second|third|last|other|old|same|wrong) (?:one|option|branch|file)|"
    r"until|while i|never mind|(?:below|above)(?! \d)|in (?:the|this) example|as an example|don'?t (?:know|understand|remember|see|think|worry|need|want|mind)|not sure|i think|i guess|maybe|perhaps|probably|might|nothing|"
    r"(?:he|she|they|page|site|error|docs?|article|message) sa(?:ys|id)|(?:is|are|keeps?|was|were) (?:\w+ )?(?:failing|broken|down|locked|stuck|slow|empty|crash\w*|red|wrong|stale|hanging|blocked|out of|complaining|waiting)|"
    r"the (?:new|old|same|wrong|right|latest|whole) \w+|(?:every|each) time\b|always (?:the|a|an|this|that|these|some|my)|in (?:a|\d+|\w+) (?:minutes?|hours?|days?)|at \d{1,2}(?::\d\d)?\s?(?:am|pm)|"
    r"so (?:be|do|make|let|please|we can|you can)|has a bug|too (?:many|much|long|slow|big)|hours? left|a mess|not responding|is due)\b")
_PROGRESS = re.compile(r"(?i)\b(?:is|are|'re|am|'m)\s+(?:\w+ly\s+)?(?!migrating|moving|switching|going with|using \w+ (?:for|as|instead))\w{3,}ing\b")
_PAST = re.compile(r"(?i)^(?:i|we)\s+(?:(?:always|never|only|also)\s+)?(?:got|get|had|have|saw|see|found|forget|forgot|finished|managed|heard|pushed|tried|worked|did|was|were|made|fixed|ran|lost|spent|looked)\b(?!\s+to\b)")
_POINTING = re.compile(r"(?i)^(?:always\s+|never\s+|only\s+)?(?:do(?:n'?t| not)\s+|we\s+|i\s+)?(?:\w+\s+)(?:it|this|that|these|those|them|him|her|what|me)\b")
# "..., handle it with a toast", "... and show me the gaps", "..., fix that": the sentence ends in a request
_REQUEST = re.compile(r"(?i)(?:,|\band\b|\bthen\b|\bso\b)\s+(?:please\s+)?(?:show|tell|give|send|handle|fix|change|add|remove|update|kill|make|move|rename|write|check|find|explain|do|try|run|see|let)\s+(?:it|that|this|them|me|us|the|a|an|one|why|what|if|whether)\b")
# one particular thing, or one that is not there yet: "the upload function", "a retry", "my draft"
_PARTICULAR = re.compile(r"(?i)\b(?:the|this|that|these|those|my|your|his|her|their|a|an|another)\s+\w+|\bhere\b")
_VALUE_HINT = re.compile(r"`[^`]+`|\b[\w.-]+/[\w./-]*|\b\w+[_.]\w+|\b\d")

_ALWAYS = re.compile(r"(?i)^(?:from now on\b|always\b|never\b|(?:do not|don'?t) ever\b|(?:we|i)\s+(?:always|never|only)\b|every\b|each\b|all\b.{3,40}\b(?:must|need|are|should|go|use)\b)|\bmust(?: always| never| not)?\b|\bmake sure (?:that )?(?:every|all|each|to always)\b")
_DONT = re.compile(r"(?i)^(?:do not|don'?t|avoid|no)\s+\w+")
_DO = re.compile(r"(?i)^(?:use|prefer|keep|write|name|format|squash|run|start|put|store|follow|document|add|test|build|deploy|sort|indent|log|return|commit)\s+\w+")
_GENERAL = re.compile(r"(?i)\b(?:every|all|any|each|always|never|new|without|instead of|rather than|(?<!do )not|over|before (?:you|a|an|every|each)|under \d|below \d|by hand|when \w+ing)\b"
                      r"|^(?:(?:do not|don'?t|avoid)\s+)?\w+\s+(?:(?!the\b|this\b|that\b|it\b|a\b|an\b)[\w-]+\s+){0,2}?(?!this\b|the\b)[\w-]*[a-rt-z]s\b"
                      r"|^(?:(?:do not|don'?t)\s+)?\w+\s+(?:\w+\s+){0,3}(?:for|in|with|as)\s+(?!this\b|the\b|it\b)\S+")
_EVERY = re.compile(r"(?i)\b(?:every|all|any|each|always|never|whenever|by default|from now on|in general|before (?:every|each|any|\w+ing))\b")
_CALL_ME = re.compile(r"(?i)^call me [a-z][\w'-]*(?=$|,| not\b| and not\b)")
# "Branches are named feature/<ticket>", "Migrations are written by hand": how a whole kind of thing is
_KIND = re.compile(r"(?i)^(?!(?:the|this|these|those|some|many|most|his|her|its|as|is|yes|always|does|was)\b)(?:[\w-]+\s+){0,2}?[\w-]*[a-rt-z]s\s+(?:(?:are|must be|should be)\s+(?:always\s+|never\s+|only\s+)?(?:\w+ed|written|kept|built|chosen|run|read|sent|set|made|given)\s+"
                   r"(?:by|in|with|from|as|on|to|via|using|at|under|after|before|for|\S*[/<`])|(?:must|should|need|come from|go (?:to|in|into|next to|under)|live (?:in|at|under|next to))\s+\S)")
_WE = re.compile(r"(?i)^(?:in this (?:repo|project|codebase),?\s+)?we(?:\s+(?:all|also|only|always|never|do not|don'?t|no longer))*\s+(?:use|follow|prefer|deploy|ship|support|build|name|keep|store|write|review|require|commit|test|run|release|avoid|target|host|format|allow|pin|tag|squash|rebase|merge|document|log|call|track|publish)\s+\S")
_CHOSE = re.compile(r"(?i)^(?:we|i)(?:'ve|\s+have)?\s+(?:decided|chose|agreed|settled|standardi[sz]ed|picked)\s+\w+|^we(?:'re|\s+are|'ll|\s+will)\s+(?:going with|switching to|moving to|migrating to|using)\s|^we\s+(?:moved|switched|migrated)\s+(?:from|to)\s")
_LIKE = re.compile(r"(?i)^i(?:\s+(?:really|usually|always|much))?\s+(?:prefer|like|hate|love|dislike)\s+(?!the\b|this\b|that\b|it\b|to know\b)\S|^i(?:'d| would)\s+rather\s+have\s|^my\s+(?:editor|shell|name|time ?zone|role|os|keyboard|language|preference)\b.{0,30}\b(?:is|are)\b|^i\s+(?:work|live)\s+in\b|^i\s+(?:use|speak)\s+\w+\s+(?:as|for)\s+my\b")
_SUBJECT = r"(?:our|the|this|all|error|feature|release|test|generated|business|secrets?|docs|money|commit|integration)\b(?:\s+[\w./'-]+){0,5}?"
_IS = re.compile(rf"(?i)^{_SUBJECT}\s+(?:uses?|runs?\s+(?:on|at|in)|lives?\s+(?:in|at|on|under)|(?:is|are)\s+(?:always\s+|never\s+|only\s+)?(?:written|built|stored|kept|hosted|deployed|managed|defined|described|documented|generated|called|named|configured|read-only|based|in\s+\S*[/.]\S+)"
                 r"|needs?|requires?|talks?\s+to|owns?|returns?|starts?\s+(?:with|at)|goes?\s+(?:in|to|through)|belongs?\s+(?:in|to)|supports?|follows?|depends?\s+on|targets?|must)\b"
                 r"|(?i:^(?:[\w-]+\s+){1,4}(?:go|goes|lives?|belongs?)\s+(?:in|at|under)\s+(?:the\s+)?\S*[/.]\S+)")
_OUR = re.compile(r"(?i)^our\s+(?:\w+\s+){1,4}?(?:is|are)\s+\S")
_COMMAND = re.compile(
    r"(?i)\b(?:tests?|build|lint|linter|format|typecheck|deploy|release|start|dev|run)\s+(?:command|script|step)\s+(?:is|are)\b"
    r"|\b(?:run|running|start)\s+(?:the\s+)?(?:\w+\s+)?(?:tests?|build|lint|linter|app|server|formatter)\s+(?:with|using|via)\s+(?!-)|\b(?:tests?|build|linter?)\s+(?:is|are|runs?)\s+(?:run\s+)?(?:with|via|using)\s"
    r"|^we\s+(?:deploy|release|ship|build|lint)\s+(?:with|via|using)\s")


# People also start a sentence small ("we use pytest. never push to main"), but not after "e.g."
_NEXT = re.compile(r"(?<=[.!?])\s+(?=[A-Z`])|(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)(?<!etc\.)(?<!vs\.)(?<!approx\.)(?<!\.\.\.)\s+(?=[a-z])", re.ASCII)


def sentences(text: str) -> list[str]:
    parts: list[str] = []
    for chunk in re.split(r"\n+", text):
        parts += _NEXT.split(chunk.strip())
    return [p.strip() for p in parts if p.strip()]


def kind(text: str) -> str:
    """The topic of something the person asked to be kept, whatever its form."""
    return _topic(text.strip(), True)


def _topic(s: str, explicit: bool) -> str:
    """The topic of a lasting statement, or '' when nothing says it lasts."""
    if _COMMAND.search(s):
        return "commands"
    if _LIKE.search(s) or _CALL_ME.search(s):
        return "preferences"
    told = (_DONT.match(s) or _DO.match(s)) and _GENERAL.search(s) and (explicit or _EVERY.search(s) or not _PARTICULAR.search(s))
    rule = _ALWAYS.search(s) or _WE.match(s) or told
    if rule and not (_POINTING.match(s) and not explicit):
        return "conventions"
    if _CHOSE.search(s) or _IS.match(s) or _KIND.match(s) or (_OUR.match(s) and (_VALUE_HINT.search(s) or re.search(r"(?i)\b(?:branch|language|framework|database|users?|license|editor|server|provider)\b.*\b(?:is|are)\b", s))):
        return "facts"
    if explicit:
        return "preferences" if re.match(r"(?i)i\b|my\b", s) else "conventions" if re.search(r"(?i)\b(?:always|never|use|don'?t)\b", s) else "facts"
    return ""


def by_rules(text: str) -> list[Fact]:
    """Lasting statements in what a person typed, at most :data:`MAX_PER_TURN`. Pure; no I/O."""
    from axon.features import memory_files as mf
    if not text or text.lstrip().startswith(("/", "#", "!")) or len(text) > MAX_PROMPT_CHARS or _CODEISH.search(text):
        return []
    found: list[Fact] = []
    for sent in sentences(text):
        s = _LEAD.sub("", sent).strip().rstrip(".! ").strip()
        if "?" in sent[-3:]:
            continue
        explicit, m = False, _REMEMBER.match(s)
        if m:
            s, explicit = m.group(1).strip().rstrip("."), True
        scope = "project"
        if _CHAT_ONLY.search(s):
            s, scope = _CHAT_ONLY.sub(" ", s).strip(), "session"
        if not MIN_FACT_CHARS <= len(s) <= MAX_FACT_CHARS or (not explicit and _ASKS.match(s)):
            continue
        if _PASSING.search(s) or (not explicit and _REQUEST.search(s)) or (not explicit and (_PROGRESS.search(s) or _PAST.match(s))):
            continue
        topic = _topic(s, explicit) or ("conventions" if scope == "session" and (_DONT.match(s) or _DO.match(s)) else "")
        if not topic or mf.scan_secrets(sent):
            continue
        s = s[0].upper() + s[1:]
        if all(tx.norm(s) != tx.norm(f.text) for f in found):
            found.append(Fact(s, topic, explicit, scope, sent))
        if len(found) >= MAX_PER_TURN:
            break
    return found
