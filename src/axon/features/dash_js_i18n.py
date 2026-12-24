"""Interface languages for the web app: the translation layer, its Settings row, its routes and the coverage count.

How it works (so it is easy to add to):
  * ``features/i18n/en.json`` holds every translatable string as ``"key": "English text"``; ``te.json`` and ``hi.json`` hold the
    same keys in Telugu and Hindi. A key missing from a language falls back to English. ``{name}`` marks a value filled in at run time.
  * New code can call ``t('key')`` or ``t('key', {name: value})``.
  * Code that already writes English literals needs no change: the page script swaps any text, ``title``, ``aria-label`` or
    ``placeholder`` that is exactly an English catalog string (or matches one with ``{name}`` slots) for the chosen language.
    Code, file paths, tool output and model replies are never touched (``pre``, ``code``, ``.md``, terminal, diffs, ``translate="no"``).
  * To translate a new string: add the key to the three JSON files. ``python -m axon.features.dash_js_i18n`` prints the coverage.

The engine is the first thing /static/app.js runs (and is also served on its own as /static/i18n.js); a chosen language's
catalog is fetched from /static/i18n/<code>.json. The choice is kept in this browser (localStorage "axon-lang"), like Appearance.
"Reply in this language" is the one server-side part: ``replyLanguage`` in settings.json, one line in the system prompt.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

import json
import re
import sys
from pathlib import Path
from typing import Any

from axon.features.i18n_data import CODES, LANGS, catalog, placeholders, reply_line

I18N_ENGINE_JS = web_file("js/i18n-engine.js")

# App-scope part: `t` for every module, and the Language group of Settings > Appearance.
JS_I18N = web_file("js/i18n.js")

I18N_CSS = web_file("css/i18n.css")


# Telugu glyphs sit small in their em box, Devanagari a little less so. The sheets give many labels 11 to 13 px; for those two languages
# this adds a copy of each small-size rule under html:lang(..) with a larger size, so the page's own sheets stay as they are.
_SCALE = {"te": (14.0, 1.5), "hi": (13.0, 1.0)}   # language: (largest size that gets bigger, extra px)


def lang_type_scale(css: str) -> str:
    out: list[str] = []
    stack: list[tuple[str, list[str]]] = []
    pos, n = 0, len(css)
    while pos < n:
        o, c = css.find("{", pos), css.find("}", pos)
        if o == -1 and c == -1:
            break
        if o != -1 and (c == -1 or o < c):
            head = css[pos:o].strip()
            nxt_close, nxt_open = css.find("}", o + 1), css.find("{", o + 1)
            if head.startswith("@") or (nxt_open != -1 and nxt_open < nxt_close):
                stack.append((head, []))
                pos = o + 1
                continue
            m = re.search(r"(?:^|;)\s*font-size:\s*([\d.]+)px", css[o + 1:nxt_close])
            if m and not any(h.startswith(("@keyframes", "@font-face")) for h, _r in stack):
                size = float(m.group(1))
                for code, (limit, extra) in _SCALE.items():
                    if 9 <= size <= limit:
                        sels = ",".join(f"html:lang({code}) {x.strip()}" for x in head.split(",") if x.strip() and "@" not in x)
                        if sels:
                            (stack[-1][1] if stack else out).append(f"{sels}{{font-size:{size + extra:g}px}}")
            pos = nxt_close + 1
        else:
            if stack:
                head, rules = stack.pop()
                if rules and not head.startswith(("@keyframes", "@font-face")):
                    (stack[-1][1] if stack else out).append(f"{head}{{{''.join(rules)}}}")
            pos = c + 1
    return "\n".join(out) + "\n"


def asset(name: str) -> tuple[str, str] | None:
    """Served under /static/: ``i18n.js`` (the engine) and ``i18n/<code>.json`` (one catalog)."""
    if name == "i18n.js":
        langs = [{"id": c, "en": e, "native": n} for c, e, n in LANGS]
        js = I18N_ENGINE_JS.replace("__LANGS__", json.dumps(langs, ensure_ascii=False)).replace("__EN__", json.dumps(catalog("en"), ensure_ascii=False))
        return js.replace("</", "<\\/"), "text/javascript; charset=utf-8"
    m = re.fullmatch(r"i18n/([a-z]{2})\.json", name)
    if m and m.group(1) in CODES:
        return json.dumps(catalog(m.group(1)), ensure_ascii=False), "application/json; charset=utf-8"
    return None


# ─── routes (called from dash_api.py) ──────────────────────────────────────

def _reply_now(srv: Any) -> str:
    try:
        return str(getattr(srv.settings_obj(), "reply_language", "") or "")
    except Exception:
        return ""


def get(srv: Any, route: str, qs: dict[str, str]) -> dict[str, Any] | None:
    if route == "/api/i18n/state":
        return {"reply": _reply_now(srv), "langs": [{"id": c, "name": e, "native": n} for c, e, n in LANGS]}
    return None


def post(srv: Any, route: str, body: dict[str, Any]) -> dict[str, Any] | None:
    if route != "/api/i18n/reply":
        return None
    from axon.features.dash_common import DashError
    code = str(body.get("lang") or "").strip().lower()
    if code and code not in CODES:
        raise DashError("unknown language", 400)
    from axon.commands.common import update_settings, update_settings_file
    if update_settings_file({"replyLanguage": code or None}) is None:
        raise DashError("could not write settings.json", 500)
    srv._settings_cache.clear()
    for rt in srv.all_runtimes():
        update_settings(rt.agent, reply_language=code)
    return {"ok": True, "reply": code, "line": reply_line(code)}


# ─── coverage ──────────────────────────────────────────────────────────────

_LITERAL = re.compile(r"'((?:[^'\\\n]|\\.)*)'")
_SKIP_VALUE = re.compile(r"[_{}<>=$\\]|^https?:|/api/|\.js\b|#/")


def source_strings_by_file(root: Path | None = None) -> dict[str, list[str]]:
    """The user-visible English strings in each page script, found by a simple scan: quoted literals that start like a word or
    sentence. A scan cannot be exact (it also catches a few non-visible words and misses strings built from parts), so the
    coverage percentage is an estimate, stated as such."""
    root = root or Path(__file__).parent
    out: dict[str, list[str]] = {}
    for f in sorted(root.glob("dash_js_*.py")) + sorted(root.glob("web/js/*.js")):
        if f.name in ("dash_js_i18n.py", "dash_js_a11y.py", "a11y.js", "i18n.js", "i18n-engine.js"):
            continue
        seen: dict[str, None] = {}
        text = re.sub(r'^\s*"""[\s\S]*?"""', "", f.read_text(encoding="utf-8"), count=1)
        for ln in text.splitlines():
            ln = re.sub(r"\s//\s.*$", "", ln)
            for m in _LITERAL.finditer(ln):
                s = m.group(1).replace("\\'", "'")
                if len(s) < 3 or not re.search(r"[A-Za-z]{3}", s) or not re.match(r"[A-Z][a-z]", s) or _SKIP_VALUE.search(s):
                    continue
                seen.setdefault(s.strip(), None)
        out[f.name] = list(seen)
    return out


def source_strings(root: Path | None = None) -> list[str]:
    seen: dict[str, None] = {}
    for strings in source_strings_by_file(root).values():
        for x in strings:
            seen.setdefault(x, None)
    return list(seen)


# The modules that draw the app frame: left rail, top bar, toolbar, composer, menus, Progress panel, turn header, dialogs, Settings.
FRAME_FILES = ("frame.js", "workbench.js", "workbench-panels.js", "workbench-rail.js", "chat.js", "settings.js", "core.js", "tools.js")


def _matches(strings: dict[str, str]) -> Any:
    exact = {v.strip() for v in strings.values()}
    pats = []
    for v in strings.values():
        if placeholders(v):
            pats.append(re.compile("^" + r"[\s\S]+?".join(re.escape(p) for p in re.split(r"\{\w+\}", v.strip())) + "$"))
    return lambda s: s in exact or any(p.match(s) for p in pats)


def coverage(root: Path | None = None) -> dict[str, Any]:
    """Counts: keys per language, and how many of the page-script strings the English catalog (and each language) covers."""
    en = catalog("en")
    strings = source_strings(root)
    in_en = _matches(en)
    covered_keys = {k for k, v in en.items() if v}
    by_file = source_strings_by_file(root)
    out: dict[str, Any] = {"strings_in_scripts": len(strings), "keys": len(en),
                           "strings_covered_by_catalog": sum(1 for s in strings if in_en(s)), "languages": {}}
    for code in CODES:
        if code == "en":
            continue
        cat = catalog(code)
        translated = {k for k in covered_keys if cat.get(k)}
        kept = {k for k in translated if cat[k] == en[k]}
        in_lang = _matches({k: en[k] for k in translated})
        covered = sum(1 for s in strings if in_lang(s))
        frame = [x for f in FRAME_FILES for x in by_file.get(f, [])]
        fcov = sum(1 for x in frame if in_lang(x))
        out["languages"][code] = {"keys_translated": len(translated), "kept_in_english": len(kept), "keys_missing": len(covered_keys - translated),
                                  "strings_covered": covered, "percent": round(100.0 * covered / max(1, len(strings)), 1),
                                  "frame_strings": len(frame), "frame_covered": fcov, "frame_percent": round(100.0 * fcov / max(1, len(frame)), 1),
                                  "uncovered_frame": [x for x in frame if not in_lang(x)]}
    return out


def main() -> None:
    c = coverage()
    print(f"English strings found in the page scripts (estimate): {c['strings_in_scripts']}")
    print(f"Catalog keys: {c['keys']}; scripts strings the catalog covers: {c['strings_covered_by_catalog']}")
    for code, d in c["languages"].items():
        name = next(e for k, e, _n in LANGS if k == code)
        print(f"{name}: {d['keys_translated']}/{c['keys']} keys translated ({d['kept_in_english']} deliberately kept in English), "
              f"{d['strings_covered']}/{c['strings_in_scripts']} script strings covered = {d['percent']}%")
        print(f"  app frame modules only: {d['frame_covered']}/{d['frame_strings']} = {d['frame_percent']}%")
        if "--missing" in sys.argv:
            print("  not yet translated (frame):")
            for x in d["uncovered_frame"]:
                print("   ", x)


if __name__ == "__main__":
    main()
