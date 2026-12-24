"""The server's own say on risky browser actions, so the checks do not live only in the extension (BR-6, BR-11).

``untrusted.guard`` asks :func:`risk` before a browser tool runs. What it names is a question that no allow rule, mode or
hook answers; it goes to whoever answers this conversation's approvals (panel, page, phone, terminal). What a button is
called is taken from the rows of the pages Axon read; a page can add rows of its own, which can only add questions."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote_plus, urlsplit

# The same words content.js asks about (RISKY, RISKY2); tests keep the two copies equal.
RISKY = re.compile(r"submit|pay\b|payment|purchase|buy|place order|order now|confirm|send|apply|delete|remove|sign ?up|register|checkout|book|donate|publish|transfer|subscribe|authorize|unsubscribe|agree|accept|cancel (my |your )?(subscription|account|order)", re.I)
RISKY2 = re.compile(r"\b(erase|wipe|deactivate|close account|withdraw|approve|post|place (a )?bid)\b|löschen|kaufen|bezahlen|absenden|senden|bestellen|bestätigen|überweisen|kündigen|supprimer|acheter|payer|envoyer|commander|confirmer|valider|eliminar|borrar|comprar|pagar|enviar|confirmar|transferir|elimina|acquista|\bpaga\b|invia|conferma|excluir|apagar|verwijderen|kopen|betalen|verzenden|bevestigen|удалить|купить|оплатить|отправить|подтвердить|हटाएं|खरीदें|भुगतान|भेजें|తొలగించు|కొనండి|చెల్లించు|పంపు|削除|購入|支払|送信|注文|確認|删除|刪除|购买|購買|支付|付款|提交|发送|發送|确认|삭제|구매|결제|보내기|확인|제출", re.I)

# A row of BrowserRead: ref | kind | name | ...  Only things that are pressed, not fields. An action's answer lists a new
# one with "+ " in front, and a changed one as: ref kind "name" ...; its first line follows the page-text mark.
_PRESSED = r"(?:button|link|menuitem\w*|tab|option|div|span|clickable)"
_ROW = re.compile(rf'^(?:<page-text \w+>)?(?:\+ )?((?:f\d+\.)?e\w+)(?: \| {_PRESSED} \| ([^|\n]+?)(?=\||</page-text |$)| {_PRESSED} "([^"\n]+)")', re.M)


def risky_rows(text: str) -> dict[str, str]:
    """ref -> name, for the buttons and links of a page whose name says they delete, buy, send and the like."""
    out: dict[str, str] = {}
    for ref, name, changed in _ROW.findall(text):
        name = (name or changed).strip()
        if RISKY.search(name) or RISKY2.search(name):
            out[ref] = name
    return out


def pressed(refs: dict[str, str], tool: str, args: dict[str, Any]) -> str:
    """The risky name this call presses, or ''."""
    if tool == "BrowserClick" and not args.get("ref"):          # by its words: any risky button they may mean
        text = " ".join(str(args.get("text") or "").split())
        if RISKY.search(text) or RISKY2.search(text):
            return text
        return next((n for n in refs.values() if text and text.lower() in n.lower()), "")
    if tool == "BrowserClick" or (tool == "BrowserAct" and args.get("action") == "key" and args.get("key") in ("Enter", " ", "Space")):
        return refs.get(str(args.get("ref") or ""), "")
    return ""


def carries_data(url: str, profile: dict[str, str]) -> bool:
    """Does the address take something along: a query, a fragment, a user name, or one of the saved details?"""
    try:
        parts = urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return True
    if parts.query or parts.fragment or "@" in parts.netloc:
        return True
    whole = unquote_plus(url).lower()
    return any(len(v) >= 4 and v.lower() in whole for k, v in profile.items() if not k.startswith("file:"))


def risk(seen: Any, tool: str, args: dict[str, Any]) -> str:
    """Why this call needs the person ('' when the server sees no reason). The extension keeps its own checks: it knows
    the target of clicks by position and of Enter in a form, which the server cannot see."""
    if tool == "BrowserNavigate" and seen.external:
        url = str(args.get("url") or "").strip()
        if url.rstrip(".,;:!?/") not in seen.urls:          # an address somebody gave is not the model's invention
            from axon.features.browser_bridge import load_profile
            if carries_data(url, load_profile()):
                return "this opens an address with data in it that the model put together"
    name = pressed(seen.risky, tool, args)
    return f"this presses “{name[:100]}”" if name else ""
