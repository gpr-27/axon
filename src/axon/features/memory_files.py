"""Memory files: scopes, frontmatter, safe writes, trash, index health, staleness, export/import.

Scopes (each is one folder of ``<slug>.md`` files plus a ``MEMORY.md`` index of one-line pointers):

* ``global``  ``~/.axon/memory/``                         every project (private)
* ``project`` ``~/.axon/projects/<key>/memory/``          this project (private; where the model saves)
* ``repo``    ``<workspace>/.axon/memory/``               this project, kept in the repo (shared when committed)

A memory file has frontmatter ``name, description, type (user|feedback|project|reference), scope,
created, updated``. Nothing is deleted or overwritten in place: the previous version goes to the
trash first (``~/.axon/memory-trash/`` for global, ``~/.axon/projects/<key>/memory-trash/<scope>/``
otherwise) and ``restore`` brings it back.

Every change holds the write lock of :mod:`axon.memory.db`, so two Axon processes never lose each other's work, and goes
through :func:`_put`, which changes the file, its history, the index and the facts in ``memory.db`` as one step.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from axon.storage import NOT_A_SECRET, NOT_A_TEMPLATE

_log = logging.getLogger(__name__)

SCOPES = ("global", "project", "repo")
SCOPE_ALIASES = {"user": "global", "auto": "project", "local": "project", "workspace": "repo", "shared": "repo"}
TYPES = ("user", "feedback", "project", "reference")
INDEX = "MEMORY.md"
STALE_DAYS = 90
POINTER_DESC_CHARS = 160
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ITEMS = 500
EXPORT_FORMAT = "axon-memory-export"
_SAFE_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,100}\.md$")
_POINTER = re.compile(r"^\s*[-*]\s*\[([^\]]*)\]\(([^)\s]+\.md)\)\s*(?:[-—:]+\s*)?(.*)$")
_CATEGORY_TYPE = {"preferences": "user", "conventions": "feedback", "architecture": "project", "debugging": "reference"}


def norm_scope(scope: str) -> str:
    s = (scope or "").strip().lower()
    s = SCOPE_ALIASES.get(s, s)
    if s not in SCOPES:
        raise ValueError(f"Unknown memory scope '{scope}'. Use global, project or repo.")
    return s


def _home() -> Path:
    from axon import storage
    return storage.axon_home()


def scope_dir(ws: Path, scope: str) -> Path:
    scope = norm_scope(scope)
    if scope == "global":
        return _home() / "memory"
    if scope == "repo":
        return Path(ws) / ".axon" / "memory"
    from axon import storage
    return storage.memory_dir(Path(ws))


def trash_dir(ws: Path, scope: str) -> Path:
    scope = norm_scope(scope)
    if scope == "global":
        return _home() / "memory-trash"
    from axon import storage
    return storage.project_dir(Path(ws)) / "memory-trash" / scope


def index_path(ws: Path, scope: str) -> Path:
    return scope_dir(ws, scope) / INDEX


def today() -> str:
    return date.today().isoformat()


def slugify(text: str, limit: int = 60) -> str:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return "-".join(words)[:limit].strip("-") or f"memory-{int(time.time())}"


def one_line(text: str, limit: int = 0) -> str:
    s = " ".join(str(text or "").split())
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


# ─── Secrets ────────────────────────────────────────────────────────────────

_SECRET_LABELS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"\bsk-(?:ant-|proj-|or-v1-|live-|test-)?[A-Za-z0-9_\-]{16,}"), "API key (sk-…)"),
    (re.compile(r"\b(?:AIza|AQ\.)[0-9A-Za-z_\-]{30,}"), "Google API key"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}|\bglpat-[A-Za-z0-9_\-]{20,}"), "git host token"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), "Slack token"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}"), "Hugging Face token"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "JWT"),
    (re.compile(r"(?i)\b(?:bearer|token)\s+[A-Za-z0-9._\-+/=]{16,}"), "bearer token"),
    (re.compile(r"(?i)\b[A-Z0-9_]*(?:API[_-]?KEY|ACCESS[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]*\s*[=:]\s*['\"]?" + NOT_A_SECRET + r"[^\s'\"]{6,}"),
     "key/secret/password assignment"),
    (re.compile(r"(?i)://[^/\s:@]*:" + NOT_A_TEMPLATE + NOT_A_SECRET + r"[^@\s/]{3,}@"), "password in a URL"),
]


# Key formats that are recognisable without a label. Published test and publishable keys (pk_...) are not secrets.
_LIVE_KEYS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}|\bwhsec_[A-Za-z0-9+/=]{16,}"), "Stripe key"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{30,}|\bpypi-[A-Za-z0-9_\-]{32,}"), "package registry token"),
    (re.compile(r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}|\bSK[0-9a-f]{32}\b|\bkey-[0-9a-f]{32}\b"), "mail or SMS service key"),
    (re.compile(r"\bGOCSPX-[A-Za-z0-9_\-]{20,}|\bya29\.[A-Za-z0-9_\-]{20,}"), "Google credential"),
    (re.compile(r"\bshp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}|\bsq0(?:atp|csp)-[A-Za-z0-9_\-]{22,}"), "shop or payment token"),
    (re.compile(r"\bdo[op]_v1_[a-f0-9]{40,}|\bsbp_[a-f0-9]{40}|\bsb_secret_[A-Za-z0-9_\-]{20,}|\bATATT3[A-Za-z0-9_\-=]{20,}"
                r"|\bAC[0-9a-f]{32}\b|\blin_api_[A-Za-z0-9]{30,}|\bntn_[A-Za-z0-9]{40,}|\bxapp-\d-[A-Za-z0-9\-]{20,}"), "service token"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{40,}|\bxai-[A-Za-z0-9]{40,}|\bpplx-[A-Za-z0-9]{40,}|\br8_[A-Za-z0-9]{30,}|\bnvapi-[A-Za-z0-9_\-]{40,}"), "AI provider key"),
    (re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{16,}"
                r"|https://discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{30,}"), "webhook URL"),
]

# Secrets said in words: "the staging db password is ...", "my PIN is ...", "account number 1234 5678".
_PASS = (r"(?:pass(?:word|wd|code|phrase)|pass phrase|pwd|pw\b|pass(?=\s{1,4}(?:for|is)\b)|(?:wi-?fi|network)[ -]key"
         r"|contrase(?:\u00f1|n)a|clave\b|passwort|kennwort|mot de passe|senha|wachtwoord)")
_PASS_HINTS = ("pass", "pwd", "pw", "key", "contrase", "clave", "kennwort", "senha", "wachtwoord")
_KEYWORD = (r"(?:(?:api|access|secret|private|signing|encryption|licen[cs]e|account)[ _-]?(?:access[ _-]?)?keys?|(?:client|webhook|shared|app)[ _-]?secrets?"
            r"|secrets?|(?:[a-z]+[ _-])?tokens?|credentials?|creds)")
_FOR = r"(?:\s{1,4}(?:for|of|on|to|in|at|del|de|do|da|du|des|vom)\s{1,4}(?:[\w.@/-]{1,40}\s{1,4}){0,4}?[\w.@/-]{1,40})?"         # "password for the staging db is"
_IS = (r"\s{0,4}(?:(?:\bis\b|\bare\b|\bwas\b|\bremains\b|\bes\b|\bist\b|\best\b|\blautet\b|(?<!\w)\u00e9(?!\w)|['\u2019]s\b)(?:\s{1,4}(?:now|still|currently|just|always|set\s{1,4}to|changed\s{1,4}to|called))?\s{0,4}[:=]?"
       r"|=>|->|=|:)[ \t]{0,4}")
_VALUE = r"(?P<v>\"[^\"\n]{3,80}\"|'[^'\n]{3,80}'|`[^`\n]{3,80}`|\S{1,2000})"
# (words one of which must be in the text at all, pattern, kind of value, label)
_SAID: list[tuple[tuple[str, ...], re.Pattern[str], str, str]] = [
    (_PASS_HINTS, re.compile(rf"(?i)\b(?P<k>{_PASS}){_FOR}{_IS}{_VALUE}"), "password", "password"),
    (("key", "secret", "token", "cred"), re.compile(rf"(?i)\b(?P<k>{_KEYWORD}){_FOR}{_IS}{_VALUE}"), "key", "key or token"),
    (_PASS_HINTS, re.compile(rf"(?i)\b(?P<k>{_PASS})\s{{1,4}}(?:(?:was\s{{1,4}}|is\s{{1,4}})?(?:changed|set|reset|updated)\s{{1,4}})?(?:to\s{{1,4}})?{_VALUE}"), "strong", "password"),
    (("pass", "pwd"), re.compile(rf"(?i)(?:^|(?<=[\s,;(]))(?P<v>[^\s\"'`]{{4,64}})\s{{1,4}}(?:is|as|for)\s{{1,4}}(?:the|my|our|a)\s{{1,4}}(?:[\w-]{{1,40}}\s{{1,4}}){{0,3}}?(?P<k>{_PASS})(?=\s{{0,4}}(?:[.,;!)]|$))", re.M),
     "strong", "password"),
    (("cred", "login", "log-in"), re.compile(r"(?i)\b(?P<k>credentials?|creds|login|log-in)" + _FOR + _IS + r"[\w.@+-]+\s{0,4}[/:]\s{0,4}(?P<v>\S+)"), "strong", "password"),
    (("pin", "code", "otp", "cvv", "cvc"), re.compile(r"(?i)\b(?P<k>pin(?:[ -]?(?:code|number|no\.?))?|(?:secret|security|access|door|gate|entry|alarm|unlock|verification|one[ -]time|2fa|mfa|backup|sort)[ -]code"
                r"|otp|cvv2?|cvc2?)" + _FOR + _IS + r"[\"'`]?(?P<v>\d[\d -]{1,10}\d)(?!\w|\.\d)"), "pin", "PIN or code"),
    (("acc", "a/c", "routing", "sort", "iban", "passport", "security", "ssn"), re.compile(r"(?i)\b(?P<k>(?:(?:bank|savings|checking|current)\s{1,4})?(?:account|acct|a/c|routing|sort|iban|passport|social\s{1,4}security)\s{0,4}(?:number|num\b|no\b\.?|#)|ssn|iban)"
                + _FOR + r"(?:" + _IS + r"|\s{1,4})[\"'`]?(?P<v>(?:[A-Z]{1,2}\s?)?\d[\d -]{4,32}\d)(?!\w|\.\d)"), "account", "account number"),
]
_NOT_SHOWN = re.compile(r"^[\"'`]?(?:\[|<|\$|%|\{|\*{3}|\.{2}|x{3,}|\(|#)", re.I)       # [REDACTED], <password>, $VAR, ****, ...
_NOT_VALUE = frozenset("""a an the not no none null nil undefined empty blank unset missing absent required optional mandatory needed wrong right
incorrect correct invalid valid weak strong short long expired stale old new same different unique shared public private secret safe secure insecure
plain plaintext hashed salted encrypted encoded hidden masked visible stored saved kept managed held read written set used unused given passed sent
value known unknown available unavailable supported ignored checked rejected accepted allowed forbidden disabled enabled static dynamic temporary permanent
random generated per in on at from for by to with without via of as and or but if when where what which that this these those then it its always never
only also just still now here there my your our their his her good bad ok okay fine true false yes str string int bytes bool text varchar char object
hash bcrypt scrypt argon kerberos ldap oauth saml username email name password passphrase passcode token key secret admin-only case-sensitive below
above first last next default defaults better best worse simple complex important sensitive confidential typed entered asked prompted sync async gone lost done open free seen dead late easy hard next back
sent safe same fine zero null once""".split())
_TECH = re.compile(r"(?i)^(?:sha-?\d[\w/-]*|md5|pbkdf2[\w-]*|argon2\w*|bcrypt[\w-]*|scrypt[\w-]*|aes-?\d*[\w-]*|rsa-?\d*|ed25519|base-?\d+[\w-]*|utf-?\d+"
                   r"|oauth-?\d?|auth0|saml-?\d?|oidc|rfc-?\d+|[hrep]s\d{3}|hmac[\w-]*|x-?509|jwt|2fa|mfa|1password|lastpass|bitwarden|keepass\w*|http[s2]?"
                   r"|v?\d+(?:\.\d+)+|v\d+|\d+(?:st|nd|rd|th)|(?:min|max|at)-?\d+|\d+[-+]?(?:bits?|bytes?|chars?|characters?|digits?|days?|hours?|h|minutes?"
                   r"|mins?|m|seconds?|secs?|s|x)|\d+-(?:bit|byte|char|character|digit|day|hour|minute|second|word)\w*)$")
_NAME_LIKE = re.compile(r"^(?:[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|[\w.\[\]]+\(.*|[\w.]+\[.*|[a-z_]\w*(?:\.[A-Za-z_]\w*)+(?:\[.*)?|[a-z]+(?:_[a-z]+)+)$")  # DB_PASSWORD, os.getenv(..), auth[1], cfg.db.pass, db_password
_PATH_LIKE = re.compile(r"^(?:~|\.{1,2})?/|^[\w.-]+(?:/[\w.-]+)+\.\w{1,8}$|^[a-z-]+(?:/[a-z-]+)+$|^[a-z][a-z0-9+.-]*://", re.I)
_SUPPOSED = re.compile(r"(?i)\b(?:if|when(?:ever)?|whether|unless|until|once|while|(?<!remember )(?<!note )that|ensure|check|verify|assert|validate|sure|because|so)\b[^.!?;\n]*$")
_WORDY_END = re.compile(r"(?:ed|ing|able|ible|ful|less|ive|ous|ally|ly)$")


# Passwords given to a command.
_IN_COMMAND = [re.compile(p) for p in (
    r"(?:\s-u|\s--user)[ =]{1,3}[\"']?[\w.@+-]{1,64}:(?P<v>[^\s\"']{3,200})",
    r"--(?:password|passwd|pass|token|secret|client-secret|api-key)[ =]{1,3}[\"']?(?P<v>(?=[^\s\"']*[\d!@#%^&*_.$-])[^\s\"'-][^\s\"']{3,200})",
    r"\bredis-cli\b[^\n]{0,200}?\s-a\s{1,4}[\"']?(?P<v>[^\s\"'`]{3,200})",
    r"\bhtpasswd\s{1,4}-[A-Za-z]{0,6}b[A-Za-z]{0,6}(?:[ \t]{1,4}[^\s;|&`]{1,200}){1,2}?[ \t]{1,4}[\"']?(?P<v>[^\s\"'`;|&]{3,200})[\"']?(?=[ \t]*(?:$|[;|&`\n]))",
    r"\b(?:docker\s{1,4}login|sqlcmd|zip|unzip)\b[^\n]{0,200}?\s-[pP]\s{0,4}[\"']?(?P<v>(?=[^\s\"']*[\d!@#%^*])[^\s\"'`/.:-][^\s\"'`:]{3,200})",
    r"\bpass(?:in|out)?\s{1,4}pass:(?P<v>[^\s\"']{3,200})",
    r"\bsshpass\s{1,4}-p\s{0,4}[\"']?(?P<v>[^\s\"']{3,200})",
    r"\b(?:mysql|mysqldump|mariadb)\b[^\n]{0,200}?\s-p[\"']?(?P<v>[^\s\"']{3,200})",
    r"(?i)\b(?:auth|account|login|creds|credentials)\b[^\n]{0,40}?(?:\bis\b|:|=|\bwith\b)\s{0,4}[a-z][\w.-]{0,40}:(?P<v>(?=[^\s:]*[\d!@#$%^&*])[^\s:/{}]{6,200})",
)]
_REFERENCE = re.compile(r"(?i)^[\"'`]?" + NOT_A_SECRET + r"(?!\$[A-Z_{(])")

# The last resort: a sentence that speaks of a secret and holds something that looks made up. When unsure, do not store it.
_CUE = re.compile(rf"(?i)(?<![a-z])(?:{_PASS}|secret|token|api[ _-]?key|(?:access|private|signing|encryption|master|licen[cs]e|deploy)[ _-]key|credentials?|creds"
                  r"|log(?:ged)?[ -]?in|sign(?:ed)?[ -]?in|(?:recovery|backup|2fa|mfa)[ -](?:\w+[ -])?codes?|(?:otp|totp)[ -](?:seed|secret)|security answer|\bsid\b|service[ -]account|bind(?:s)?|authenticat\w{0,6}|unlock(?:s)?)(?![a-z])")
_SENTENCE = re.compile(r"[^\n]+?(?:[.!?](?=\s)|$)", re.M)
_PLAIN_NAME = re.compile(r"^(?:[A-Z]{2,10}-\d+"                                   # PROJ-123
                         r"|[a-z]+(?:-(?:[a-z]+|\d+))+|[a-z]+\d{0,2}(?:_(?:[a-z]+\d{0,2}|v?\d{1,3}))+"  # eu-west-10, test_oauth2_v3
                         r"|[a-z0-9-]+(?:\.[a-z0-9-]+)+|[\w.-]+:\d+"               # db01.internal, localhost:5432
                         r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\S+\.[a-z]{1,4})$")        # an address, a file


def _made_up(v: str) -> bool:
    if len(v) < 6 or any(c in v for c in "(){}[]<>=/\\") or _TECH.match(v) or _PLAIN_NAME.match(v) or v.startswith("$") or not any(c.isalpha() for c in v):
        return False
    if re.search(r"[!@#$%^&*~|?]", v):
        return True
    digits = sum(c.isdigit() for c in v)
    if len(v) >= 7 and re.fullmatch(r"[A-Za-z]{2,}\d[A-Za-z]{2,}", v):
        return True
    return digits >= 2 or (digits == 1 and bool(re.search(r"[a-z][A-Z]|[A-Z].*[-_.]|[-_.].*[A-Z]", v)))


# A quoted word after a password word, or a bare word right after one: "log in with password 'x'", "use password orchard".
_QUOTED = re.compile(rf"(?i)(?<![a-z])(?:{_PASS})(?![a-z])[^\n.!?;\"'`]{{0,60}}?(?<![\w=])[\"'`](?P<v>[^\s\"'`]{{4,64}})[\"'`]")
_BARE = re.compile(rf"(?i)(?<![a-z-])(?:{_PASS})[ \t]{{1,4}}(?P<v>[a-z]{{5,40}})(?![a-z])(?=[ \t]{{0,4}}(?:$|[.,;!)])|[ \t]{{1,4}}(?:for|on|to|and)\b)", re.M)
# Words that follow "password" when the text is about passwords and not giving one.
_ABOUT = frozenset("""access attempt audit auth authentication autofill box breach change changes check column confirmation dialog encryption entry
expiry field fields file files flow form generator handling hash hasher history input length level logic manager mask page policy prompt protection provider
recovery requirement requirements reset resets rotation rule rules screen security sharing storage store strength support sync system table test tests
toggle type update validation validator vault verification""".split())


def _word_after(text: str) -> list[tuple[int, int, str]]:
    out = []
    for rx in (_QUOTED, _BARE):
        for m in rx.finditer(text):
            v = m.group("v").lower()
            if not (v in _NOT_VALUE or v in _ABOUT or _NAME_LIKE.match(m.group("v")) or _PATH_LIKE.match(v) or _NOT_SHOWN.match(v)
                    or (rx is _BARE and _WORDY_END.search(v))):
                out.append((*m.span("v"), "password"))
    return out


# "the safe code is 4417": any code with a number is taken to open something, unless it is a kind of code that does not.
_CODE = re.compile(r"(?i)\b(?:(?P<pre>[a-z]{2,20})[ -])?code(?:[ \t]{1,4}(?:for|to|on|of)[ \t]{1,4}(?:(?:the|our|my|a)[ \t]{1,4})?(?P<post>[a-z-]{2,20})){0,1}"
                   r"(?:[ \t]{1,4}(?:[a-z]{2,20}[ \t]{1,4}){0,2}?(?:is|was)\b|[ \t]{0,4}[:=])(?:[ \t]{1,4}(?:now|still))?[ \t]{0,4}[\"'`]?(?P<v>\d{3,10}#?)(?![\w]|\.\d)")
_OTHER_CODES = frozenset("""area country dial dialing zip postal error errors exit status response return result http source op product color colour
language currency tax region country build reason event type char key scan bar qr exchange swift hs sic naics diagnostic billing cost project""".split())


def _near_a_cue(text: str) -> list[tuple[int, int, str]]:
    out = []
    for s in _SENTENCE.finditer(text):
        if len(s.group(0)) > 600 or not _CUE.search(s.group(0)):
            continue
        for w in re.finditer(r"[^\s\"'`,;]+", s.group(0)):
            v = w.group(0).rstrip(".:!?)]}>")
            if _made_up(v) and _REFERENCE.match(v):
                out.append((s.start() + w.start(), s.start() + w.start() + len(v), "secret near a password word"))
    return out


def _strong(v: str) -> bool:
    """Does this look like a made-up value and not a word: letters with digits or symbols, or capitals inside."""
    core = v.rstrip("!?")
    letters, digits = any(c.isalpha() for c in core), any(c.isdigit() for c in core)
    if digits and (letters or re.search(r"[^\w\s.,-]", v)):
        return True
    return letters and (bool(re.search(r"[!@#$%^&*+=~|?]", core)) or core.count("-") >= 3
                        or (bool(re.search(r"[a-z][A-Z]", core)) and not re.search(r"(?i)pass|pwd|secret|token|hash|key", core)))


def _is_secret_value(kind: str, raw: str, before: str, after: str, in_words: bool) -> bool:
    quoted = len(raw) > 2 and raw[0] in "\"'`" and raw[-1] == raw[0]
    v = (raw[1:-1] if quoted else raw).strip().rstrip(".,;:)]}>\"'`")
    word = v.rstrip("!?")
    if len(v) < 4 or "..." in raw or "\u2026" in raw or _NOT_SHOWN.match(raw) or _TECH.match(word) or _NAME_LIKE.match(v) or _PATH_LIKE.match(v):
        return False
    if re.match(r"(?i)\s*(?:-\s*)?(?:characters?|chars?|digits?|bits?|bytes?|minutes?|hours?|days?|seconds?|hashed|encoded|encrypted)\b", after):
        return False
    if word.lower() in _NOT_VALUE:
        return False
    if kind == "key":
        named = re.fullmatch(r"[A-Za-z]+(?:[-:_][A-Za-z]+)*[-:_]\d{1,4}", v)                      # approval-123, step:2
        return len(v) >= 8 and any(c.isdigit() for c in v) and any(c.isalpha() for c in v) and " " not in v and not named
    if _strong(v):
        return kind == "password" or len(v) >= 6
    if kind != "password":
        return False
    if v.isdigit():
        return True
    if quoted:
        return bool(re.fullmatch(r"[\w-]+(?: [\w-]+){0,7}", v)) and v.split()[0].lower() not in _NOT_VALUE - {"correct"}
    # One plain word that ends the sentence ("the password is banana"), said as a fact and not as a condition.
    ends = not after.strip() or after.lstrip(" \t")[:1] in "\n" or raw[-1] in ".,;!)" or bool(re.match(r"\s*(?:[).,;!]|(?:and|but|now|for|on)\b)", after))
    return (in_words and ends and len(word) >= 4 and bool(re.fullmatch(r"[A-Za-z]+(?:-[A-Za-z]+)*", word)) and not _WORDY_END.search(word.lower())
            and not _SUPPOSED.search(before))


# "the passphrase is correct horse battery staple": several plain words, none of them grammar
_PHRASE = re.compile(rf"(?i)\b(?:passphrase|pass phrase|unlock phrase|recovery phrase|seed phrase|mnemonic){_FOR}{_IS}(?P<v>[a-z]+(?:[ -][a-z]+){{2,23}})(?=\s*(?:[.,;!)]|$))", re.M)
_CARD = re.compile(r"(?<![\w.-])(?:\d{13,19}|\d{4}([ -])\d{4}\1\d{4}\1\d{4}|\d{4}([ -])\d{6}\2\d{4,5})(?![\w]|[.-]\d)")
_CARD_PREFIX = re.compile(r"^(?:4\d{15}|5[1-5]\d{14}|2(?:2[2-9]|[3-6]\d|7[01])\d{13}|2720\d{12}|3[47]\d{13}|6(?:011|5\d\d|4[4-9]\d)\d{12}|3(?:0[0-5]|[68]\d)\d{11}"
                          r"|35(?:2[89]|[3-8]\d)\d{12}|62\d{14,17})$")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")


# What opens something, a login written as two fields, a Wi-Fi key, a security answer, a long random key after its name.
_OPENS = r"(?:alarm|door|gate|garage|safe|lock|locker|building|entry|entrance|lift|elevator|suitcase|padlock|front door|office door|phone|tablet|sim)"
_MORE = [(re.compile(rx), label) for rx, label in (
    (rf"(?i)\b{_OPENS}[ -]code[ \t]{{1,4}}(?P<v>\d{{3,10}}#?)(?![\w]|\.\d)", "PIN or code"),
    (rf"(?i)\b{_OPENS}[ \t]{{1,4}}(?:opens|unlocks|is[ \t]{{1,4}}(?:opened|unlocked))[ \t]{{1,4}}(?:with|by)[ \t]{{1,4}}(?P<v>\d{{3,10}}#?)(?![\w]|\.\d)", "PIN or code"),
    (r"(?i)\b(?:login|user(?:[ _-]?name)?|account)\s{0,4}[:=]\s{0,4}[^\s,;/|]{1,64}[ \t,;/|]{1,4}(?:and[ \t]{1,4})?(?:pw|pwd|pass|password)\s{0,4}[:=]\s{0,4}(?P<v>[^\s,;\"'`]{4,64})", "password"),
    (r"(?i)\b(?:wi-?fi|wlan|ssid)\b[^.\n]{0,80}?\bkey(?:[ \t]{1,4}is|[ \t]{0,4}[:=])?[ \t]{1,4}(?P<v>(?=[^\s]*[\d-])[^\s,;]{8,64})", "password"),
    (r"(?i)\bsecurity[ \t]{1,4}(?:question[ \t]{1,4})?answer(?:[ \t]{1,4}is\b|[ \t]{0,4}[:=])[ \t]{0,4}(?P<v>[^\n]{3,120})", "security answer"),
    (r"(?i)\banswer[ \t]{1,4}to[ \t]{1,4}(?:my|the|our)[ \t]{1,4}security[ \t]{1,4}question[ \t]{1,4}is[ \t]{1,4}(?P<v>[^\n]{3,120})", "security answer"),
    (r"(?i)\bcombination[ \t]{1,4}is[ \t]{1,4}(?P<v>\d[\d -]{2,20}\d)(?!\w|\.\d)", "PIN or code"),
    (r"(?i)\bwi-?fi[ \t]{0,4}[:=][ \t]{0,4}[^\s/|,;]{1,40}[ \t]{0,4}[/|][ \t]{0,4}(?P<v>(?=[^\s]*\d)[^\s,;]{8,64})", "password"),
    (r"(?i)\b[\w.@-]{1,64}/(?P<v>(?=[^\s/]*\d)[^\s/]{4,64})[ \t]{1,4}is[ \t]{1,4}(?:the|our|my)[ \t]{1,4}(?:login|credentials|creds)\b", "password"),
    (r"(?i)\b(?:login|credentials|creds)[ \t]{1,4}(?:is|are)[ \t]{1,4}[a-z][\w.-]{0,40}:(?P<v>[^\s:/,;]{4,64})", "password"),
    (r"(?i)\b(?:passwords|passcodes)[ \t]{1,4}are[ \t]{1,4}(?:[^\s,;]{1,64}(?:,[ \t]{0,4}|[ \t]{1,4}and[ \t]{1,4})){0,3}?(?P<v>(?=[^\s,;]*\d)[^\s,;]{4,64})", "password"),
    (r"(?i)\b(?:passwords|passcodes)[ \t]{1,4}are[ \t]{1,4}(?:[^\s,;]{1,64}(?:,[ \t]{0,4}|[ \t]{1,4}and[ \t]{1,4})){1,3}(?P<v>(?=[^\s,;]*\d)[^\s,;]{4,64})", "password"),
    (r"(?i)\bkey[ \t]{1,4}to[ \t]{1,4}(?:the|our|my)[ \t]{1,4}(?:[\w-]{1,30}[ \t]{1,4}){0,2}is[ \t]{1,4}(?P<v>(?=[^\s]*\d)(?=[^\s]*[a-z])[A-Za-z0-9_+/=-]{10,200})(?![\w.])", "key or token"),
    (r"(?i)\b(?:ssn|social(?:[ \t]{1,4}security)?(?:[ \t]{1,4}(?:number|no\.?))?)[ \t]{1,4}(?:is[ \t]{1,4})?(?P<v>\d{3}-\d{2}-\d{4})(?!\w)", "account number"),
    (r"(?i:\bpassport\b[ \t:=]{1,4}(?:is[ \t]{1,4})?)(?P<v>[A-Z]{1,2}\d{6,8})(?!\w)", "account number"),
    (r"(?i:\b(?:secret|token|key|password)\b[ \t:=]{1,4})(?P<v>(?=[^\s]*[a-z])(?=[^\s]*[A-Z])(?=[^\s]*\d)[A-Za-z0-9][A-Za-z0-9+/_=-]{31,200})(?![\w.])", "key or token"),
)]


def _more(text: str) -> list[tuple[int, int, str]]:
    return [(*m.span("v"), label) for rx, label in _MORE for m in rx.finditer(text)
            if (v := m.group("v").split()[0].lower().rstrip(".,;")) not in _NOT_VALUE and _REFERENCE.match(m.group("v"))
            and not _NOT_SHOWN.match(v) and not _NAME_LIKE.match(m.group("v")) and not _TECH.match(v)]


def _luhn(digits: str) -> bool:
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _iban_ok(s: str) -> bool:
    s = s.replace(" ", "")
    return 15 <= len(s) <= 34 and int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def _said_secrets(text: str) -> list[tuple[int, int, str]]:
    """(start, end, label) of values that are secret by what is said about them, by their format, or by their check digit."""
    out: list[tuple[int, int, str]] = [(m.start(), m.end(), label) for rx, label in _LIVE_KEYS for m in rx.finditer(text)]
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if _CARD_PREFIX.match(digits) and _luhn(digits):
            out.append((m.start(), m.end(), "card number"))
    out += [(m.start(), m.end(), "account number") for m in _IBAN.finditer(text) if _iban_ok(m.group(0))]
    out += [(*m.span("v"), "password in a command") for rx in _IN_COMMAND for m in rx.finditer(text) if _REFERENCE.match(m.group("v")) and not m.group("v").isdigit()]
    out += _near_a_cue(text) + _word_after(text) + _more(text)
    out += [(*m.span("v"), "PIN or code") for m in _CODE.finditer(text)
            if not {(m.group("pre") or "").lower(), (m.group("post") or "").lower()} & _OTHER_CODES]
    low = text.lower()
    for hints, rx, kind, label in _SAID:
        if not any(h in low for h in hints):
            continue
        pos = 0
        while (m := rx.search(text, pos)) is not None:
            a, b = m.span("v")
            raw = m.group("v")
            pos = max(m.start() + 1, m.end("k"))
            if kind in ("pin", "account"):
                n = sum(c.isdigit() for c in raw)
                before = text[max(0, m.start() - 24):m.start()].lower()
                if kind == "pin" and (not 3 <= n <= 10 or re.search(r"(?:gpio|version|led|header|package|dependency|io)\s+$", before)):
                    continue
                if kind == "account" and n < 6:
                    continue
                out.append((a, b, label))
            elif _is_secret_value(kind, raw, text[max(0, m.start() - 160):m.start()], text[b:b + 24],
                                  in_words=bool(re.search(r"[a-z]", low[m.end("k"):a]))):
                q = raw[0] in "\"'`" and raw[-1] == raw[0] and len(raw) > 2
                tail = 0 if q else len(raw) - len(raw.rstrip(".,;:)]}>\"'`"))
                head = 1 if raw[0] in "\"'`" else 0
                out.append((a + head, b - (1 if q else tail), label))
    for m in _PHRASE.finditer(text):
        if not set(m.group("v").lower().split()) & _NOT_VALUE - {"correct"}:
            out.append((m.start("v"), m.end("v"), "passphrase"))
    return out


def scan_secrets(text: str) -> list[str]:
    """Labels of the secret-looking values in ``text`` (empty when clean)."""
    if not text:
        return []
    found = [label for rx, label in _SECRET_LABELS if rx.search(text)]
    if not found:
        try:
            from axon.session.activity import redact_text
            if redact_text(text) != text:
                found.append("secret value")
        except Exception:
            pass
    return list(dict.fromkeys(found + [label for _a, _b, label in _said_secrets(text)]))


def redact(text: str) -> str:
    try:
        from axon.session.activity import REDACTED, redact_text
        text = redact_text(text)
    except Exception:
        return text
    end = len(text) + 1
    for a, b, _label in sorted(_said_secrets(text), key=lambda x: (-x[1], x[0])):
        b = min(b, end)                      # overlapping finds: cut the union once, from the end of the text
        if a < b:
            text = text[:a] + (REDACTED if b != end else "") + text[b:]
            end = a
    return text


# ─── Reading ────────────────────────────────────────────────────────────────

@dataclass
class Memory:
    scope: str
    path: Path
    name: str
    description: str
    type: str
    created: str
    updated: str
    body: str
    modern: bool                      # has the name/description/type frontmatter
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.path.stem

    @property
    def file(self) -> str:
        return self.path.name

    def updated_date(self) -> date | None:
        return _parse_date(self.updated)


def _parse_date(value: Any) -> date | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return datetime.fromtimestamp(float(s)).date()
    except (ValueError, OverflowError, OSError):
        return None


def derive_description(body: str) -> str:
    for ln in body.splitlines():
        t = ln.strip().lstrip("#").strip()
        if t:
            return one_line(t, POINTER_DESC_CHARS)
    return ""


def parse_memory(path: Path, scope: str) -> Memory | None:
    from axon.agent.memory import split_frontmatter
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        mtime = datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()
    except OSError:
        return None
    meta, body = split_frontmatter(raw)
    body = body.strip("\n")
    name = str(meta.get("name") or meta.get("title") or "").strip() or path.stem
    desc = str(meta.get("description") or "").strip()
    typ = str(meta.get("type") or "").strip().lower()
    created = str(meta.get("created") or "").strip()
    if not created and meta.get("created_at"):
        d = _parse_date(meta.get("created_at"))
        created = d.isoformat() if d else ""
    updated = str(meta.get("updated") or "").strip()
    if not updated and meta.get("modified"):
        d = _parse_date(meta.get("modified"))
        updated = d.isoformat() if d else ""
    modern = bool(meta.get("name") and meta.get("description") and meta.get("type"))
    if not typ:
        typ = _CATEGORY_TYPE.get(str(meta.get("category") or "").lower(), "project")
    shown_body = re.sub(r"\A#\s+.*?(?:\n+|$)", "", body, count=1).strip() if body.startswith("# ") else body.strip()
    return Memory(scope=scope, path=path, name=name, description=desc or derive_description(shown_body),
                  type=typ, created=created or mtime, updated=updated or mtime, body=shown_body,
                  modern=modern, meta=meta)


def leads_out(folder: Path) -> bool:
    """``<repository>/.axon/memory`` is really somewhere else. A repository decides what is in it, so it could point at
    private files of this computer."""
    root = os.path.realpath(Path(folder).parent.parent)
    return not Path(os.path.realpath(folder)).is_relative_to(root)


def is_link(entry: Any) -> bool:
    """A note of a repository that is a link, or a second name of another file."""
    try:
        return bool(entry.is_symlink() or entry.stat(follow_symlinks=False).st_nlink > 1)
    except OSError:
        return True


def _of_repo(directory: Path) -> bool:
    return directory.name == "memory" and directory.parent.name == ".axon" and directory != _home() / "memory"


def memory_files(directory: Path) -> list[Path]:
    try:
        repo = _of_repo(directory)
        if repo and leads_out(directory):
            return []
        return sorted(p for p in directory.glob("*.md")
                      if p.is_file() and p.name != INDEX and not p.name.startswith(".") and not (repo and is_link(p)))
    except OSError:
        return []


def list_memories(ws: Path, scopes: tuple[str, ...] | list[str] | None = None, type_: str = "") -> list[Memory]:
    """Every memory, in the order ``/memory`` numbers them: scope, then type, then name."""
    out: list[Memory] = []
    for scope in scopes or SCOPES:
        scope = norm_scope(scope)
        d = scope_dir(ws, scope) if scope != "project" else _project_dir_nocreate(ws)
        if d is None or not d.is_dir():
            continue
        items = [m for m in (parse_memory(p, scope) for p in memory_files(d)) if m is not None]
        items.sort(key=lambda m: (TYPES.index(m.type) if m.type in TYPES else len(TYPES), m.name.lower(), m.file))
        out += items
    if type_:
        out = [m for m in out if m.type == type_]
    return out


def _project_dir_nocreate(ws: Path) -> Path | None:
    from axon import storage
    if os.environ.get("AXON_AUTO_MEMORY_DIR", "").strip():
        return storage.memory_dir(Path(ws))
    return storage.project_dir(Path(ws), create=False) / "memory"


def find_memory(ws: Path, key: str, items: list[Memory] | None = None) -> Memory | None:
    """By list number, ``scope:id``, id/file name, exact name, or a unique id prefix."""
    items = list_memories(ws) if items is None else items
    key = (key or "").strip()
    if not key:
        return None
    if key.isdigit():
        i = int(key) - 1
        return items[i] if 0 <= i < len(items) else None
    scope = ""
    if ":" in key and key.split(":", 1)[0].lower() in (*SCOPES, *SCOPE_ALIASES):
        scope, key = key.split(":", 1)
        scope = norm_scope(scope)
        items = [m for m in items if m.scope == scope]
    k = key.lower().removesuffix(".md")
    for m in items:
        if m.id.lower() == k or m.name.lower() == k:
            return m
    hits = [m for m in items if m.id.lower().startswith(k)]
    return hits[0] if len(hits) == 1 else None


# ─── Writing ────────────────────────────────────────────────────────────────

def _fm_val(v: str) -> str:
    s = one_line(v).strip("'\"")
    if s.startswith("[") and s.endswith("]"):
        s = f"({s[1:-1]})"
    return s


def render_memory(name: str, description: str, type_: str, scope: str, created: str, updated: str, body: str,
                  extra: dict[str, Any] | None = None) -> str:
    lines = ["---", f"name: {_fm_val(name)}", f"description: {_fm_val(description)}", f"type: {type_}",
             f"scope: {scope}", f"created: {created}", f"updated: {updated}"]
    for k, v in (extra or {}).items():
        if k in ("name", "description", "type", "scope", "created", "updated", "modified") or not re.match(r"^\w+$", str(k)):
            continue
        if isinstance(v, (list, dict)):
            continue
        lines.append(f"{k}: {_fm_val(str(v))}")
    lines += ["---", "", body.strip(), ""]
    return "\n".join(lines)


def _write_atomic(path: Path, text: str) -> None:
    from axon.session.store import atomic_write_text
    atomic_write_text(path, text)


def trash_copy(ws: Path, scope: str, path: Path, kind: str) -> Path | None:
    """Keep a copy of ``path`` in the trash (kind: replaced | deleted | moved). Returns the copy."""
    try:
        if not path.is_file():
            return None
        d = trash_dir(ws, scope)
        d.mkdir(parents=True, exist_ok=True)
        data = path.read_bytes()
        for old in sorted(d.glob(f"*~*~{path.name}"))[-3:]:    # same bytes already kept recently
            if old.read_bytes() == data:
                return old
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        dest = d / f"{stamp}~{kind}~{path.name}"
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(dest)
        return dest
    except OSError:
        return None


@dataclass
class WriteResult:
    path: Path
    action: str                      # created | updated | unchanged
    backup: Path | None = None
    redacted: list[str] = field(default_factory=list)
    warning: str | None = None       # index size warning
    replaced: list[str] = field(default_factory=list)      # statements elsewhere in this scope that this one replaced

    def notes(self) -> list[str]:
        out = []
        if self.replaced:
            out.append("Replaced what it contradicts: " + "; ".join(self.replaced) + " (/memory restore has the old version).")
        if self.redacted:
            out.append("Redacted " + ", ".join(self.redacted) + " before saving (secrets are never stored in memory).")
        if self.backup:
            out.append(f"Previous version kept: {self.backup}")
        if self.warning:
            out.append(self.warning)
        return out


def _trash_text(ws: Path, scope: str, file: str, text: str) -> None:
    """Keep a text that could not be written because somebody edited the note meanwhile."""
    d = trash_dir(ws, scope)
    _write_atomic(d / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}~replaced~{file}", text)


def _finish_write(ws: Path, scope: str, path: Path, before: str | None, text: str | None, action: str, note: str, who: Any = None) -> str | None:
    """The file part of one change: the note itself, its history entry and its line in the index. Returns the index warning.
    Runs again after a crash, so each step looks at what is there."""
    from axon.features import memory_history as _mh
    if text is None:
        if path.is_file():
            path.unlink()
    elif before != text:
        _write_atomic(path, text)
    with _mh.writing_as(who.actor, who.session) if who is not None else contextlib.nullcontext():
        _mh.record(ws, _mh.note_key(scope, path.name), before, text, action, note=note)
    if text is None:
        remove_index_entry(ws, scope, path.name)
        return None
    mem = parse_memory(path, scope)
    return upsert_index(ws, scope, mem.name, path.name, mem.description) if mem is not None else None


def _put(ws: Path, scope: str, path: Path, before: str | None, text: str | None, action: str, note: str = "", who: Any = None) -> str | None:
    """Make ``text`` the content of a note (None: delete it), everywhere at once."""
    from axon.features import memory_history as _mh
    from axon.features import memory_page
    from axon.memory import store as _st
    st = _st.get()
    with memory_page.after(ws):
        if st is None:
            return _finish_write(ws, scope, path, before, text, action, note, who)
        who = who or _st.who_is(_mh._ACTOR.get(), _mh._SESSION.get())
        return st.put(ws, scope, path.name, text, who, action, lambda: _finish_write(ws, scope, path, before, text, action, note, who), note)


def _locked(fn: Any) -> Any:
    """Run a read-modify-write of memory files alone: no other Axon process or thread changes memory meanwhile."""
    @functools.wraps(fn)
    def run(*a: Any, **k: Any) -> Any:
        from axon.features import memory_page
        from axon.memory import store as _st
        with _st.lock(), memory_page.after(a[0]):
            return fn(*a, **k)
    return run


def _record(ws: Path, path: Path, action: str, scope: str) -> None:
    try:
        from axon.session.library import record_saved
        record_saved(path, action=action, source="memory", workspace=ws,
                     item={"type": "memory", "name": path.stem, "scope": scope})
    except Exception:
        pass


@_locked
def write_memory(ws: Path, scope: str, *, name: str, body: str, description: str = "", type_: str = "project",
                 file: str = "", extra: dict[str, Any] | None = None, created: str = "",
                 expected_sha: str | None = None, note: str = "", who: Any = None) -> WriteResult:
    """Create or update one memory: secrets redacted, previous version trashed, written atomically, indexed.
    ``note``: a remark for the history entry. ``who``: who said it (:class:`axon.memory.store.Who`), else from ``writing_as``.
    ``expected_sha``: the sha256 of the file text the caller read; a different current text raises
    ``memory_history.Conflict`` and nothing is written."""
    scope = norm_scope(scope)
    name = one_line(name) or "memory"
    type_ = type_ if type_ in TYPES else "project"
    labels = scan_secrets("\n".join((name, description, body)))
    if labels:
        name, description, body = redact(name), redact(description), redact(body)
    d = scope_dir(ws, scope)
    if scope == "repo" and leads_out(d):
        raise OSError(f"{d} is a link to a folder outside this repository. Axon does not read or write notes there.")
    d.mkdir(parents=True, exist_ok=True)
    fname = file if file and _SAFE_FILE.match(file) else slugify(name) + ".md"
    path = d / fname
    if not file:   # a different memory with the same slug gets a free name
        n = 2
        while path.exists():
            cur = parse_memory(path, scope)
            if cur is not None and (cur.name.lower() == name.lower() or cur.body.strip() == body.strip()):
                break
            path = d / f"{slugify(name)}-{n}.md"
            n += 1
    existing = parse_memory(path, scope) if path.exists() else None
    if expected_sha is not None:
        from axon.features import memory_history as _mh
        _mh.check(f"'{name}'", path, expected_sha)
    desc = one_line(description) or derive_description(body)
    stamp = today()
    if existing is not None:
        keep = {k: v for k, v in existing.meta.items() if k not in ("name", "title", "description", "type", "scope")}
        keep.update(extra or {})
        text = render_memory(name, desc, type_, scope, created or existing.created, stamp, body, keep)
    else:
        text = render_memory(name, desc, type_, scope, created or stamp, stamp, body, extra)
    backup = None
    if path.exists():
        try:
            same = path.read_text(encoding="utf-8", errors="replace") == text
        except OSError:
            same = False
        if same:
            upsert_index(ws, scope, name, path.name, desc)
            return WriteResult(path, "unchanged", None, labels)
        backup = trash_copy(ws, scope, path, "replaced")
        if backup is None:
            raise OSError(f"Could not keep the previous version of {path}; nothing was changed.")
    action = "updated" if existing is not None or backup else "created"
    try:
        before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
    except OSError:
        before = None
    warning = _put(ws, scope, path, before, text, action, note, who)
    _record(ws, path, action, scope)
    return WriteResult(path, action, backup, labels, warning, _replace_elsewhere(ws, scope, path.name, before, text, who, note))


def _replace_elsewhere(ws: Path, scope: str, file: str, before: str | None, text: str, who: Any, note: str) -> list[str]:
    """What a person adds by hand counts now: take out the statement it contradicts in the other notes of this scope."""
    from axon.features import memory_history as _mh
    from axon.memory import edit, store as _st
    st = _st.get()
    who = who or _st.who_is(_mh._ACTOR.get(), _mh._SESSION.get())
    if st is None or who.origin != "user" or note or st.plain(ws, scope):
        return []
    return edit.settle_contradictions(st, ws, scope, file, before, text, who)


def replace_body(ws: Path, mem: Memory, text: str, expected_sha: str | None = None) -> WriteResult:
    from axon.agent.memory import _generate_clean_title
    derived = mem.description == derive_description(mem.body)
    name, extra = mem.name, mem.meta
    if name == _generate_clean_title(mem.body):      # a title made from the old text would go on saying it in the index
        name = _generate_clean_title(text)
        extra = {**extra, "title": name} if "title" in extra else extra
    return write_memory(ws, mem.scope, name=name, body=text,
                        description=derive_description(text) if derived else mem.description,
                        type_=mem.type, file=mem.file, created=mem.created, extra=extra, expected_sha=expected_sha)


@_locked
def delete_memory(ws: Path, mem: Memory) -> Path | None:
    """Trash the file (so ``restore`` can bring it back), drop its index line. Returns the trash copy."""
    backup = trash_copy(ws, mem.scope, mem.path, "deleted")
    if backup is None and mem.path.is_file():
        raise OSError(f"Could not keep a copy of {mem.path}; not deleted.")
    _record(ws, mem.path, "deleted", mem.scope)
    try:
        _before = mem.path.read_text(encoding="utf-8", errors="replace") if mem.path.is_file() else None
    except OSError:
        _before = None
    _put(ws, mem.scope, mem.path, _before, None, "deleted")
    return backup


@_locked
def move_memory(ws: Path, mem: Memory, dest_scope: str) -> WriteResult:
    dest_scope = norm_scope(dest_scope)
    if dest_scope == mem.scope:
        raise ValueError(f"Already in the {dest_scope} scope.")
    dest = scope_dir(ws, dest_scope) / mem.file
    file = mem.file
    if dest.exists():
        cur = parse_memory(dest, dest_scope)
        if cur is None or cur.body.strip() != mem.body.strip():
            file = f"{mem.path.stem}-{mem.scope}.md"
    res = write_memory(ws, dest_scope, name=mem.name, body=mem.body, description=mem.description,
                       type_=mem.type, file=file, created=mem.created, extra=mem.meta, note=f"moved from {mem.scope}:{mem.id}")
    delete_kind = trash_copy(ws, mem.scope, mem.path, "moved")
    if delete_kind is None:
        raise OSError(f"Could not keep a copy of {mem.path}; it was copied to {res.path} but not removed.")
    _put(ws, mem.scope, mem.path, delete_kind.read_text(encoding="utf-8", errors="replace"), None, "deleted",
         f"moved to {dest_scope}:{res.path.stem}")
    return res


def scope_of_path(ws: Path, path: Path) -> str | None:
    """The memory scope whose folder holds ``path`` (a ``*.md`` file directly in it), else None."""
    try:
        p = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if p.suffix.lower() != ".md":
        return None
    for scope in SCOPES:
        try:
            if scope_dir(ws, scope).resolve() == p.parent:
                return scope
        except OSError:
            continue
    return None


def guard_write(ws: Path, path: Path, new_text: str, session: str = "") -> tuple[str, list[str]]:
    """For code that writes a memory file itself (the Write/Edit tools, in the chat ``session``): keep the version being
    replaced in the trash and redact secrets. Returns (text to write, notes to show). Other paths pass through."""
    scope = scope_of_path(ws, path)
    if scope is None:
        return new_text, []
    notes: list[str] = []
    labels = scan_secrets(new_text)
    if labels:
        new_text = redact(new_text)
        notes.append(f"Redacted {', '.join(labels)} before saving: secrets are never stored in memory.")
    p = Path(path).expanduser()
    from axon.features import memory_history as _mh
    from axon.memory import store as _st
    st = _st.get()
    if st is not None and p.name != INDEX:
        new_text, n = st.keep_out(ws, new_text)
        if n:
            notes.append(f"Left out {n} statement{'s' if n != 1 else ''} the user deleted from memory before. Only the user can add {'them' if n != 1 else 'it'} back (/memory add).")
        try:
            st.expect(p, new_text, _st.who_is("model (Write/Edit tool)", session))
        except _st.StoreUnavailable as e:             # then the change counts as made by somebody outside Axon, which is trusted no more
            _log.debug("the memory write was not announced: %s", e)
    _old = None
    if p.is_file():
        try:
            _old = p.read_text(encoding="utf-8", errors="replace")
            if _old != new_text:
                kept = trash_copy(ws, scope, p, "replaced")
                if kept:
                    notes.append(f"Previous version kept: {kept}")
        except OSError:
            pass
    if _old != new_text and p.name != INDEX:
        with _mh.writing_as("model (Write/Edit tool)", session):      # the tool writes right after this returns
            _mh.record(ws, _mh.note_key(scope, p.name), _old, new_text, "written")
    return new_text, notes


# ─── Trash ──────────────────────────────────────────────────────────────────

@dataclass
class TrashEntry:
    scope: str
    path: Path
    original: str
    kind: str
    when: str


def list_trash(ws: Path, scope: str = "") -> list[TrashEntry]:
    out: list[TrashEntry] = []
    for sc in ([norm_scope(scope)] if scope else SCOPES):
        d = trash_dir(ws, sc) if sc == "global" else _project_trash_nocreate(ws, sc)
        if d is None or not d.is_dir():
            continue
        for p in d.iterdir():
            m = re.match(r"^(\d{8}-\d{6}-\d{3})~(replaced|deleted|moved)~(.+)$", p.name)
            if m and p.is_file():
                t = datetime.strptime(m.group(1)[:15], "%Y%m%d-%H%M%S")
                out.append(TrashEntry(sc, p, m.group(3), m.group(2), t.strftime("%Y-%m-%d %H:%M")))
    out.sort(key=lambda e: e.path.name, reverse=True)
    return out


def _project_trash_nocreate(ws: Path, scope: str) -> Path | None:
    from axon import storage
    return storage.project_dir(Path(ws), create=False) / "memory-trash" / scope


@_locked
def restore(ws: Path, ref: str) -> tuple[Path, Path | None] | None:
    """Bring a trashed file back (``ref``: list number, or a file/name fragment, newest wins).
    Returns (restored path, backup of what it replaced)."""
    entries = list_trash(ws)
    ref = (ref or "").strip()
    if not entries or not ref:
        return None
    if ref.isdigit():
        i = int(ref) - 1
        entry = entries[i] if 0 <= i < len(entries) else None
    else:
        k = ref.lower().removesuffix(".md")
        entry = next((e for e in entries if k in e.original.lower() or k in e.path.name.lower()), None)
    if entry is None:
        return None
    target = scope_dir(ws, entry.scope) / entry.original
    target.parent.mkdir(parents=True, exist_ok=True)
    data = entry.path.read_bytes()
    before = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
    backup = None
    if target.exists() and target.read_bytes() != data:
        backup = trash_copy(ws, entry.scope, target, "replaced")
    text = data.decode("utf-8", errors="replace")
    if target.name == INDEX:
        _write_atomic(target, text)
    else:
        _put(ws, entry.scope, target, before, text, "restored", f"from the trash ({entry.kind} {entry.when})")
    _record(ws, target, "restored", entry.scope)
    return target, backup


# ─── Index ──────────────────────────────────────────────────────────────────

def pointer_line(name: str, file: str, description: str) -> str:
    desc = one_line(description, POINTER_DESC_CHARS)
    return f"- [{one_line(name)}]({file})" + (f" — {desc}" if desc else "")


def _read_index(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    except OSError:
        return []


@_locked
def upsert_index(ws: Path, scope: str, name: str, file: str, description: str) -> str | None:
    """Add or replace the pointer for ``file``; returns a size warning when the index is near its limit."""
    from axon.agent.memory import check_memory_index
    idx = index_path(ws, scope)
    lines = _read_index(idx) or ["# Memory index"]
    kept = [ln for ln in lines if not _line_points_to(ln, file)]
    _write_atomic(idx, "\n".join(kept + [pointer_line(name, file, description)]).rstrip() + "\n")
    return check_memory_index(idx)


@_locked
def remove_index_entry(ws: Path, scope: str, file: str) -> None:
    idx = index_path(ws, scope)
    if not idx.is_file():
        return
    lines = _read_index(idx)
    kept = [ln for ln in lines if not _line_points_to(ln, file)]
    if kept != lines:
        _write_atomic(idx, "\n".join(kept).rstrip() + "\n")


def _line_points_to(line: str, file: str) -> bool:
    m = _POINTER.match(line)
    return bool(m and m.group(2) == file)


def index_pointer(line: str) -> bool:
    """This line of an index points to a note (and is not something a person wrote there)."""
    m = _POINTER.match(line)
    return bool(m and "/" not in m.group(2) and "://" not in m.group(2))


def index_pointers(path: Path) -> list[tuple[str, str]]:
    """(file, line) for every pointer line in an index."""
    out = []
    for ln in _read_index(path):
        m = _POINTER.match(ln)
        if m and "/" not in m.group(2) and "://" not in m.group(2):
            out.append((m.group(2), ln))
    return out


@_locked
def reindex(ws: Path, scope: str, *, migrate: bool = True, dry_run: bool = False) -> dict[str, Any]:
    """Rebuild the scope's MEMORY.md from its files. Lines that are not pointers (headings, notes) are kept.
    Legacy files get the standard frontmatter first (their old text is trashed)."""
    from axon.agent.memory import check_memory_index
    scope = norm_scope(scope)
    d = scope_dir(ws, scope)
    rep: dict[str, Any] = {"scope": scope, "dir": str(d), "migrated": [], "added": [], "removed": [], "kept": 0,
                           "changed": False, "warning": None}
    if not d.is_dir():
        return rep
    idx = d / INDEX
    old_lines = _read_index(idx)
    old_ptr = {f for f, _ in index_pointers(idx)}
    mems: list[Memory] = []
    for p in memory_files(d):
        m = parse_memory(p, scope)
        if m is None:
            continue
        if migrate and not m.modern:
            rep["migrated"].append(m.file)
            if not dry_run:
                res = write_memory(ws, scope, name=m.name, body=m.body, description=m.description, type_=m.type,
                                   file=m.file, created=m.created, extra={**m.meta, "updated": m.updated})
                m = parse_memory(res.path, scope) or m
        mems.append(m)
    mems.sort(key=lambda m: (TYPES.index(m.type) if m.type in TYPES else len(TYPES), m.name.lower()))
    prose = [ln for ln in old_lines if not _POINTER.match(ln) or "/" in (_POINTER.match(ln).group(2))]
    while prose and not prose[-1].strip():
        prose.pop()
    if not prose:
        prose = ["# Memory index"]
    new_ptr = [pointer_line(m.name, m.file, m.description) for m in mems]
    text = "\n".join(prose + [""] + new_ptr).rstrip() + "\n" if new_ptr else "\n".join(prose).rstrip() + "\n"
    files = {m.file for m in mems}
    rep["added"] = sorted(files - old_ptr)
    rep["removed"] = sorted(old_ptr - files)
    rep["kept"] = len(files & old_ptr)
    current = idx.read_text(encoding="utf-8", errors="replace") if idx.is_file() else ""
    rep["changed"] = text != current
    if rep["changed"] and not dry_run and (mems or idx.is_file()):
        if idx.is_file():
            trash_copy(ws, scope, idx, "replaced")
        _write_atomic(idx, text)
    rep["warning"] = check_memory_index(idx) if idx.is_file() else None
    return rep


# ─── Doctor ─────────────────────────────────────────────────────────────────

@dataclass
class Finding:
    level: str        # error | warn | info
    code: str
    scope: str
    path: Path | None
    message: str


_PATH_TOKEN = re.compile(r"`([^`\s]+)`|(?<![\w/.:~-])((?:~|\.{1,2})?/?(?:[\w.\-]+/)+[\w.\-]+\.\w{1,8})(?![\w/])")
_PATH_EXT = re.compile(r"\.(py|js|jsx|ts|tsx|md|json|toml|ya?ml|rs|go|java|kt|rb|sh|css|html|sql|c|h|cpp|txt|cfg|ini|lock|swift)$", re.I)


def referenced_paths(body: str) -> list[str]:
    """Repo-looking file paths a memory names (backtick spans and bare ``dir/file.ext`` tokens)."""
    out: list[str] = []
    for m in _PATH_TOKEN.finditer(re.sub(r"```.*?```", "", body, flags=re.S)):
        tok = (m.group(1) or m.group(2) or "").strip().rstrip(".,;:)")
        tok = re.sub(r":\d+(?::\d+)?$", "", tok)
        if (not tok or "://" in tok or any(c in tok for c in "*{}<>$=|()") or tok.startswith(("-", "@"))
                or not _PATH_EXT.search(tok) or (m.group(1) and "/" not in tok and "." not in tok)):
            continue
        if tok not in out:
            out.append(tok)
    return out[:8]


def missing_paths(ws: Path, mem: Memory) -> list[str]:
    import os
    gone = []
    for tok in referenced_paths(mem.body):
        if tok.startswith("~"):
            p = Path(os.path.expanduser(tok))
        elif Path(tok).is_absolute():
            p = Path(tok)
        elif mem.scope == "global":
            continue                      # relative to which project? unknowable
        else:
            p = Path(ws) / tok
        try:
            if not p.exists():
                gone.append(tok)
        except OSError:
            continue
    return gone


def doctor(ws: Path, today_: date | None = None, stale_days: int = STALE_DAYS) -> list[Finding]:
    from axon.agent.memory import check_memory_index
    now = today_ or date.today()
    out: list[Finding] = []
    seen_body: dict[str, Memory] = {}
    for scope in SCOPES:
        d = scope_dir(ws, scope) if scope != "project" else _project_dir_nocreate(ws)
        if d is None or not d.is_dir():
            continue
        idx = d / INDEX
        mems = list_memories(ws, [scope])
        files = {m.file for m in mems}
        ptrs = index_pointers(idx)
        listed = [f for f, _ in ptrs]
        for f in sorted(files - set(listed)):
            out.append(Finding("warn", "orphan", scope, d / f, f"{f} is not in {INDEX} (the model will not see it); /memory reindex adds it"))
        for f in sorted(set(listed) - files):
            out.append(Finding("warn", "broken-link", scope, idx, f"{INDEX} points to {f}, which does not exist; /memory reindex drops it"))
        for f in sorted({f for f in listed if listed.count(f) > 1}):
            out.append(Finding("warn", "duplicate-pointer", scope, idx, f"{INDEX} lists {f} more than once; /memory reindex fixes it"))
        if idx.is_file():
            msg = check_memory_index(idx)
            if msg:
                out.append(Finding("error" if msg.startswith("Error") else "warn", "index-size", scope, idx, msg.removeprefix("Error: ")))
        names: dict[str, Memory] = {}
        for m in mems:
            if not m.modern:
                out.append(Finding("info", "legacy-format", scope, m.path, f"{m.file} has no name/description/type frontmatter; /memory reindex upgrades it"))
            elif m.type not in TYPES:
                out.append(Finding("warn", "bad-type", scope, m.path, f"{m.file} has type '{m.meta.get('type')}', expected one of {', '.join(TYPES)}"))
            prev = names.get(m.name.lower())
            if prev is not None:
                out.append(Finding("warn", "duplicate-name", scope, m.path, f"{m.file} and {prev.file} are both named '{m.name}'"))
            names[m.name.lower()] = m
            key = hashlib.sha1(" ".join(m.body.lower().split()).encode()).hexdigest() if m.body.strip() else ""
            if key and key in seen_body:
                o = seen_body[key]
                out.append(Finding("warn", "duplicate-content", scope, m.path, f"{m.scope}:{m.file} has the same text as {o.scope}:{o.file}"))
            elif key:
                seen_body[key] = m
            labels = scan_secrets(m.body + "\n" + m.description)
            if labels:
                out.append(Finding("error", "secret", scope, m.path, f"{m.file} looks like it contains a {', '.join(labels)}; remove it"))
            up = m.updated_date()
            if up is not None and now - up > timedelta(days=stale_days):
                out.append(Finding("info", "stale", scope, m.path, f"{m.file} was last updated {up.isoformat()} ({(now - up).days} days ago)"))
            gone = missing_paths(ws, m)
            if gone:
                out.append(Finding("warn", "missing-path", scope, m.path, f"{m.file} names path(s) that no longer exist: {', '.join(gone)}"))
    return out


# ─── Export / import ────────────────────────────────────────────────────────

def export_scope(ws: Path, scope: str, dest: Path | None = None) -> tuple[Path, int, list[str]]:
    """Write every memory of a scope to one JSON file. Secrets are redacted. Returns (path, count, redacted files)."""
    scope = norm_scope(scope)
    mems = list_memories(ws, [scope])
    redacted: list[str] = []
    items = []
    for m in mems:
        text = m.path.read_text(encoding="utf-8", errors="replace")
        if scan_secrets(text):
            redacted.append(m.file)
            text = redact(text)
        items.append({"file": m.file, "name": m.name, "type": m.type, "description": m.description, "content": text})
    payload = {"format": EXPORT_FORMAT, "version": 1, "scope": scope, "exported": datetime.now().isoformat(timespec="seconds"),
               "count": len(items), "memories": items}
    if dest is None:
        dest = _home() / "exports" / f"memory-{scope}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    dest = Path(dest).expanduser()
    _write_atomic(dest, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return dest, len(items), redacted


@dataclass
class ImportItem:
    file: str
    name: str
    type: str
    description: str
    body: str
    status: str = "new"            # new | same | exists
    redacted: list[str] = field(default_factory=list)


def read_import(ws: Path, source: Path, scope: str) -> tuple[list[ImportItem], list[str]]:
    """Parse and sanitise an export file. Nothing is written. Imported text is data: frontmatter is rebuilt from
    four plain fields, secrets are redacted, names are reduced to safe file names."""
    scope = norm_scope(scope)
    problems: list[str] = []
    src = Path(source).expanduser()
    if not src.is_file():
        raise ValueError(f"No such file: {src}")
    if src.stat().st_size > MAX_IMPORT_BYTES:
        raise ValueError(f"{src.name} is larger than {MAX_IMPORT_BYTES // 1024 // 1024} MB; refusing to import it.")
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        raise ValueError(f"{src.name} is not a memory export ({e}).") from e
    if not isinstance(data, dict) or data.get("format") != EXPORT_FORMAT or not isinstance(data.get("memories"), list):
        raise ValueError(f"{src.name} is not an Axon memory export (format '{EXPORT_FORMAT}' expected).")
    from axon.agent.memory import split_frontmatter
    items: list[ImportItem] = []
    taken: set[str] = set()
    d = scope_dir(ws, scope)
    for raw in data["memories"][:MAX_IMPORT_ITEMS]:
        if not isinstance(raw, dict) or not isinstance(raw.get("content"), str):
            problems.append("skipped an entry without text")
            continue
        meta, body = split_frontmatter(raw["content"])
        name = one_line(str(meta.get("name") or raw.get("name") or Path(str(raw.get("file", "memory"))).stem))
        typ = str(meta.get("type") or raw.get("type") or "project").lower()
        typ = typ if typ in TYPES else "project"
        desc = one_line(str(meta.get("description") or raw.get("description") or ""))
        labels = scan_secrets(f"{name}\n{desc}\n{body}")
        if labels:
            name, desc, body = redact(name), redact(desc), redact(body)
        base = Path(str(raw.get("file") or "")).name
        file = base if _SAFE_FILE.match(base) else slugify(name) + ".md"
        status = "new"
        target = d / file
        if target.exists():
            cur = parse_memory(target, scope)
            if cur is not None and cur.body.strip() == body.strip():
                status = "same"
            else:
                status = "exists"
                n = 2
                while (d / f"{Path(file).stem}-imported{'' if n == 2 else n}.md").exists() or f"{Path(file).stem}-imported.md" in taken:
                    n += 1
                    if n > 50:
                        break
                file = f"{Path(file).stem}-imported.md"
        if file in taken:
            file = f"{Path(file).stem}-{len(taken) + 1}.md"
        taken.add(file)
        items.append(ImportItem(file, name or Path(file).stem, typ, desc or derive_description(body), body.strip(), status, labels))
    if len(data["memories"]) > MAX_IMPORT_ITEMS:
        problems.append(f"only the first {MAX_IMPORT_ITEMS} of {len(data['memories'])} entries were read")
    return items, problems


@_locked
def apply_import(ws: Path, scope: str, items: list[ImportItem]) -> list[WriteResult]:
    """Write imported notes. They count as somebody else's: what contradicts a note that is here already is not written
    but proposed (``/memory proposals``), and what the person deleted stays out."""
    from axon.memory import store as _st
    from axon.memory import text as _tx
    st, who = _st.get(), _st.who_is("import")
    out = []
    for it in items:
        if it.status == "same":
            continue
        body, asked, kept_out = it.body, 0, 0
        if st is not None:
            st.sync(ws)
            if not st.plain(ws, scope):
                skip = set()
                for u in _tx.units(body):
                    d = st.decide(ws, scope, u.text, who)
                    if d.action == "blocked":
                        kept_out += 1
                    elif d.action in ("propose", "supersede"):
                        for old in d.old:
                            st.propose(ws, "supersede", new=u.text, old=old["text"], file=old["file"] or "", topic=it.type, reason=f"an imported note says otherwise: {d.reason}",
                                       trust=who.trust, kind=scope)
                        asked += 1
                    else:
                        continue
                    skip.add(_tx.norm(u.text))
                body, _n = _tx.drop_units(body, skip) if skip else (body, 0)
        if asked or kept_out:
            said = [f"{asked} statement{'s' if asked != 1 else ''} contradicted your notes and wait in /memory proposals"] if asked else []
            said += [f"{kept_out} you had deleted stayed out"] if kept_out else []
        if not body.strip():
            out.append(WriteResult(scope_dir(ws, scope) / it.file, "not written", None, [], f"{it.name}: " + "; ".join(said)))
            continue
        res = write_memory(ws, scope, name=it.name, body=body, description=it.description if body == it.body else "", type_=it.type,
                           file=it.file, extra={"source": "imported", "imported": today()}, who=who)
        if asked or kept_out:
            res.warning = "; ".join(filter(None, [res.warning, f"{it.name}: " + "; ".join(said)]))
        out.append(res)
    return out


# ─── Why ────────────────────────────────────────────────────────────────────

def _tok(text: str) -> int:
    return int(len(text) / 3.7)


_REASON = {
    "managed": "managed policy file (organisation-wide)",
    "user": "your user-level instructions (every project)",
    "project": "project instruction file in the directory chain",
    "auto": "project memory index (MEMORY.md of ~/.axon/projects/<key>/memory)",
    "global-memory": "global memory index (every project)",
    "repo-memory": "repo memory index (<workspace>/.axon/memory)",
}


def why_report(loader: Any, ws: Path | None = None) -> dict[str, Any]:
    """What this session loaded (path, scope, why, tokens), what is waiting, and what exists but was skipped."""
    from axon.agent.memory import (AGENTS_FILES, LOCAL_FILES, PRIMARY_FILES, RULE_DIRS, _ancestor_chain, _file_key,
                                   _rule_files, load_saved_legacy_items, managed_instruction_paths)
    ws = Path(ws or loader.workspace)
    loaded: list[dict[str, Any]] = []

    def row(node: Any, depth: int = 0, parent: str = "") -> None:
        reason = _REASON.get(node.scope, node.scope)
        if depth:
            why = f"@import from {parent}"
        elif node.reason == "path-rule":
            why = f"path rule: edited/read {node.trigger} matched {', '.join(node.paths)}"
        elif node.reason == "on-demand":
            why = f"nested file loaded when {node.trigger} was touched"
        elif node.path.parent.name == "rules" or "rules" in node.path.parts[-3:-1]:
            why = f"rule file ({reason})"
        elif node.scope == "auto" and node.path.name != INDEX:
            why = "what holds for this project, as you said it"
        else:
            why = reason
        loaded.append({"path": str(node.path), "scope": node.scope, "why": why, "depth": depth,
                       "tokens": _tok(node.content), "chars": len(node.content)})
        for ch in node.imports:
            row(ch, depth + 1, node.path.name)

    for n in loader.loaded:
        row(n)
    legacy = load_saved_legacy_items(ws)
    for path, scope, text in legacy:
        loaded.append({"path": str(path), "scope": f"saved-{scope}", "depth": 0, "tokens": _tok(text), "chars": len(text),
                       "why": "saved memory inlined (old format, no index; /memory reindex upgrades it)"})
    loaded_keys = set(loader.seen)
    waiting = [{"path": str(r.path), "paths": list(r.paths),
                "why": f"path rule: loads when a file matching {', '.join(r.paths)} is read or edited"} for r in loader.pending_rules]
    pending_keys = {_file_key(r.path) for r in loader.pending_rules}
    skipped: list[dict[str, str]] = []

    def consider(p: Path, kind: str) -> None:
        try:
            if not p.is_file():
                return
            key = _file_key(p)
        except OSError:
            return
        if key in loaded_keys or key in pending_keys:
            return
        s = str(p).replace("\\", "/")
        if loader._excluded(p):
            why = "matches memory_excludes"
        elif loader.mode == "managed-only" and kind != "managed":
            why = "instruction_files=managed-only"
        elif kind == "agents":
            why = f"AGENTS.md is read only when no AXON.md/CLAUDE.md exists (instruction_files={loader.mode})"
        else:
            try:
                empty = not p.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                empty = False
            why = "empty file" if empty else "already loaded through another path or unreadable"
        skipped.append({"path": s, "why": why})

    for p in managed_instruction_paths():
        consider(p, "managed")
    for d in _ancestor_chain(loader.workspace):
        for name in PRIMARY_FILES + LOCAL_FILES:
            consider(d / name, "project")
        for name in AGENTS_FILES:
            consider(d / name, "agents")
        for rd in RULE_DIRS:
            for r in _rule_files(d / rd):
                consider(r, "project")
    if not loader.auto_memory:
        skipped.append({"path": str(_project_index(ws)),
                        "why": "auto memory is off (autoMemoryEnabled=false or AXON_DISABLE_AUTO_MEMORY)"})
    from axon.agent.memory import AUTO_MEMORY_MAX_LINES
    for scope in SCOPES:
        idx = _scope_index_nocreate(ws, scope)
        if idx is None or not idx.is_file() or (scope == "project" and not loader.auto_memory):
            continue
        if _file_key(idx) in loaded_keys:
            n = len(_read_index(idx))
            if n > AUTO_MEMORY_MAX_LINES:
                skipped.append({"path": f"{idx} (lines {AUTO_MEMORY_MAX_LINES + 1}-{n})",
                                "why": f"over the {AUTO_MEMORY_MAX_LINES}-line load limit; trim it or /memory reindex"})
        else:
            skipped.append({"path": str(idx), "why": "index has no pointers yet"})
    total = sum(r["tokens"] for r in loaded)
    return {"loaded": loaded, "waiting": waiting, "skipped": skipped, "warnings": list(loader.warnings), "tokens": total,
            "note": "Subfolder AXON.md files load the first time a tool touches that folder."}


def _scope_index_nocreate(ws: Path, scope: str) -> Path | None:
    d = _home() / "memory" if scope == "global" else (Path(ws) / ".axon" / "memory" if scope == "repo" else _project_dir_nocreate(ws))
    return d / INDEX if d is not None else None


def _project_index(ws: Path) -> Path:
    d = _project_dir_nocreate(ws)
    return (d or Path(".")) / INDEX
