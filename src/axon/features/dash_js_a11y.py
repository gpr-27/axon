"""Accessibility layer of the web app: landmarks, a skip link, announcements of turn state, focus handling for dialogs and
menus, keyboard use of the file tree, tab lists and toolbars, plus the CSS for focus, hit targets, contrast and reduced motion.

It works from the outside: one observer finds the widgets that every page script already builds (``[role=dialog]``, ``[role=menu]``,
tab lists, the file tree) and gives each the behaviour the ARIA practices ask for, so a new page or menu gets it without extra code.
Page scripts still own their own labels; ``tests/test_feature_i18n.py`` fails on a button or icon without a name in the scripts.
"""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_A11Y = web_file("js/a11y.js")

A11Y_CSS = web_file("css/a11y.css")


# ─── a check on the page scripts: a control with no name ───────────────────

import re  # noqa: E402
from pathlib import Path  # noqa: E402

_ICON_KID = re.compile(r"^(?:svgIcon\(|wbIco\(|ico\(|icon\(|h\('svg'|[`'\"][^A-Za-z0-9]{0,3}[`'\"]$|null$|false$)")
_NAMING = ("aria-label", "aria-labelledby")


def _split_args(text: str) -> list[str]:
    """Top-level comma-separated arguments of a call body, skipping strings and brackets."""
    args, depth, cur, quote, i = [], 0, [], "", 0
    while i < len(text):
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == "\\":
                i += 1
                cur.append(text[i] if i < len(text) else "")
            elif ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        args.append("".join(cur).strip())
    return args


def _call_body(src: str, start: int) -> str | None:
    """The text between the parentheses of the call whose "(" is at *start*."""
    depth, quote, i = 0, "", start
    while i < len(src):
        ch = src[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return src[start + 1:i]
        i += 1
    return None


def find_unlabelled(src: str) -> list[str]:
    """Controls built with ``h('button' | 'input' | 'select' | 'textarea', {...}, ...kids)`` that cannot get an accessible name:
    a button whose children are only an icon or a symbol and has no aria-label, or a field with no aria-label, aria-labelledby or id
    (an id may be the target of a label's ``for``). Detectable cases only: a child that is a variable is assumed to be text."""
    found = []
    for m in re.finditer(r"\bh\(\s*'(button|input|select|textarea)'", src):
        tag = m.group(1)
        body = _call_body(src, src.index("(", m.start()))
        if body is None:
            continue
        args = _split_args(body)
        props = args[1] if len(args) > 1 and args[1].startswith("{") else ""
        kids = args[2:] if props else args[1:]
        line = src.count("\n", 0, m.start()) + 1
        if any(k in props for k in _NAMING):
            continue
        if "aria-hidden" in props:
            continue
        if tag == "button":
            if re.search(r"\bid:", props) or all(k in ("''", '""') for k in kids) and kids:
                continue      # text filled in by code afterwards: the live accessibility tree test checks these
            if all(_ICON_KID.match(k) for k in kids):
                found.append(f"line {line}: <button> with only an icon or symbol and no aria-label")
        else:
            if re.search(r"type:\s*'(?:hidden|file|submit|button)'", props) or re.search(r"\bid:", props) or "hidden" in props:
                continue
            if re.search(r"\bh\('label'", src[max(0, m.start() - 160):m.start() + len(body) + 700]):
                continue      # sits inside, or right beside, a <label> with text
            found.append(f"line {line}: <{tag}> without aria-label, aria-labelledby or id")
    return found


def scan_scripts(root: Path | None = None) -> dict[str, list[str]]:
    """find_unlabelled over every page script module, by file name."""
    root = root or Path(__file__).parent
    out = {}
    for f in sorted(root.glob("dash_js_*.py")) + sorted(root.glob("web/js/*.js")):
        if f.name in ("dash_js_a11y.py", "dash_js_i18n.py", "a11y.js", "i18n.js", "i18n-engine.js"):
            continue
        hits = find_unlabelled(f.read_text(encoding="utf-8"))
        if hits:
            out[f.name] = hits
    return out
