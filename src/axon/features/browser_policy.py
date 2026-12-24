"""The server's own say on risky browser actions, so the checks do not live only in the extension (BR-6, BR-11).

``untrusted.guard`` asks :func:`risk` before a browser tool runs. What it names is a question that no allow rule, mode or
hook answers; it goes to whoever answers this conversation's approvals (panel, page, phone, terminal). What a button is
called is taken from the rows of the pages Axon read; a page can add rows of its own, which can only add questions."""
from __future__ import annotations

import re
from typing import Any

# The same words content.js asks about (RISKY, RISKY2); tests keep the two copies equal.
RISKY = re.compile(r"submit|pay\b|payment|purchase|buy|place order|order now|confirm|send|apply|delete|remove|sign ?up|register|checkout|book|donate|publish|transfer|subscribe|authorize|unsubscribe|agree|accept|cancel (my |your )?(subscription|account|order)", re.I)
RISKY2 = re.compile(r"\b(erase|wipe|deactivate|close account|withdraw|approve|post|place (a )?bid)\b|löschen|kaufen|bezahlen|absenden|senden|bestellen|bestätigen|überweisen|kündigen|supprimer|acheter|payer|envoyer|commander|confirmer|valider|eliminar|borrar|comprar|pagar|enviar|confirmar|transferir|elimina|acquista|\bpaga\b|invia|conferma|excluir|apagar|verwijderen|kopen|betalen|verzenden|bevestigen|удалить|купить|оплатить|отправить|подтвердить|हटाएं|खरीदें|भुगतान|भेजें|తొలగించు|కొనండి|చెల్లించు|పంపు|削除|購入|支払|送信|注文|確認|删除|刪除|购买|購買|支付|付款|提交|发送|發送|确认|삭제|구매|결제|보내기|확인|제출", re.I)

# A row of BrowserRead: ref | kind | name | ...  Only things that are pressed, not fields.
_ROW = re.compile(r"^((?:f\d+\.)?e\w+) \| (?:button|link|menuitem\w*|tab|option|div|span) \| ([^|\n]+)", re.M)


def risky_rows(text: str) -> dict[str, str]:
    """ref -> name, for the buttons and links of a page whose name says they delete, buy, send and the like."""
    out: dict[str, str] = {}
    for ref, name in _ROW.findall(text):
        name = name.strip()
        if RISKY.search(name) or RISKY2.search(name):
            out[ref] = name
    return out


def pressed(refs: dict[str, str], tool: str, args: dict[str, Any]) -> str:
    """The risky name this call presses, or ''."""
    if tool == "BrowserClick" or (tool == "BrowserAct" and args.get("action") == "key" and args.get("key") in ("Enter", " ", "Space")):
        return refs.get(str(args.get("ref") or ""), "")
    return ""


def risk(seen: Any, tool: str, args: dict[str, Any]) -> str:
    """Why this call needs the person ('' when the server sees no reason). The extension keeps its own checks: it knows
    the target of clicks by position and of Enter in a form, which the server cannot see."""
    name = pressed(seen.risky, tool, args)
    return f"this presses “{name[:100]}”" if name else ""
