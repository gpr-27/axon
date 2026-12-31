"""Static page assets of the Axon dashboard: HTML shell, CSS (colours generated from the brand
palette at serve time) and the client script. No external loads; the CSP allows only same-origin."""
from __future__ import annotations

import gzip
import hashlib
import re
from functools import lru_cache

from axon.features.dash_web_files import web_file  # noqa: E402

INDEX_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>Axon</title>
<link rel="icon" type="image/svg+xml" href="/static/icon.svg">
<link rel="apple-touch-icon" href="/static/icon-180.png">
<link rel="manifest" href="/static/manifest.webmanifest">
<link rel="stylesheet" href="/static/app.css">
<script src="/static/appearance.js"></script>
</head><body>
<a class="skip-link" href="#main">Skip to the main content</a>
<div id="app"><p class="boot">Loading the dashboard...</p></div>
<script src="/static/app.js"></script>
</body></html>
"""

def index_html() -> str:
    """The page shell; ``cost-on`` on <body> when the usage_summary setting shows dollar figures in the chat."""
    from axon.ui import render
    page = INDEX_HTML.replace("<body>", '<body class="cost-on">', 1) if render.USAGE_SUMMARY else INDEX_HTML
    for name in _HASHED:                                   # the name changes with the content, so the browser may keep the file
        stem, ext = name.split(".")
        page = page.replace(f'/static/{name}"', f'/static/{stem}.{_digest(asset(name)[0])}.{ext}"')  # type: ignore[index]
    return page


_HASHED = ("app.css", "appearance.js", "app.js")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@lru_cache(maxsize=16)                                     # app.js and app.css are about 1 MB together: compress each once
def _gzipped(data: bytes) -> bytes:
    return gzip.compress(data, 9, mtime=0)


def static_response(name: str, accept_encoding: str) -> tuple[bytes, str, dict[str, str]] | None:
    """(body, type, extra headers) of ``/static/<name>``, by its plain or its hashed name."""
    m = re.fullmatch(r"(app|appearance)\.([0-9a-f]{12})\.(js|css)", name)
    found = asset(f"{m.group(1)}.{m.group(3)}" if m else name)
    if found is None:
        return None
    body, headers = found[0].encode("utf-8"), {"Vary": "Accept-Encoding"}
    if m and m.group(2) == _digest(found[0]):              # a name from before an update gets today's file, uncached
        headers["Cache-Control"] = "private, max-age=31536000, immutable"
    if "gzip" in accept_encoding.lower() and len(body) > 1024:
        body, headers["Content-Encoding"] = _gzipped(body), "gzip"
    return body, found[1], headers


APP_CSS = web_file("css/app.css")

from axon.features.dash_appearance import APPEARANCE_CSS, APPEARANCE_JS  # noqa: E402
from axon.features.dash_css import APP_LAYOUT_CSS  # noqa: E402
from axon.features.dash_design import DESIGN_CSS, FINISH_CSS, TYPE_TAIL, type_overrides  # noqa: E402
from axon.features.dash_js_cards import JS_CARDS  # noqa: E402
from axon.features.dash_js_context import CONTEXT_CSS, JS_CONTEXT  # noqa: E402
from axon.features.dash_js_chatx import CHATX_CSS, JS_CHATX  # noqa: E402
from axon.features.dash_js_compare import COMPARE_CSS, JS_COMPARE  # noqa: E402
from axon.features.dash_js_cmdcards import CMDCARDS_CSS, JS_CMDCARDS  # noqa: E402
from axon.features.dash_js_chat import JS_CHAT  # noqa: E402
from axon.features.dash_js_core import JS_CORE  # noqa: E402
from axon.features.dash_js_files import JS_FILES  # noqa: E402
from axon.features.dash_js_frame import JS_FRAME  # noqa: E402
from axon.features.dash_js_insights import JS_INSIGHTS  # noqa: E402
from axon.features.dash_js_manage import JS_MANAGE  # noqa: E402
from axon.features.dash_js_memory_extra import JS_MEMORY_EXTRA  # noqa: E402
from axon.features.dash_js_md import JS_MD  # noqa: E402
from axon.features.dash_js_settings import JS_SETTINGS  # noqa: E402
from axon.features.dash_js_subagents import JS_SUBAGENTS  # noqa: E402
from axon.features.dash_js_term import JS_TERM  # noqa: E402
from axon.features.dash_js_workbench import JS_WORKBENCH, JS_WORKBENCH_PANELS, JS_WORKBENCH_RAIL  # noqa: E402
from axon.features.dash_workbench_css import WORKBENCH_CSS  # noqa: E402
from axon.features.dash_js_tools import JS_TOOLS  # noqa: E402
from axon.features.dash_js_welcome import JS_WELCOME, WELCOME_CSS  # noqa: E402
from axon.features.dash_js_i18n import I18N_CSS, JS_I18N, asset as i18n_asset, lang_type_scale  # noqa: E402
from axon.features.dash_js_a11y import A11Y_CSS, JS_A11Y  # noqa: E402
from axon.features.dash_js_tasks import JS_TASKS, TASKS_CSS  # noqa: E402
from axon.features.dash_js_agentver import JS_AGENTVER  # noqa: E402
from axon.features.dash_vault import JS_VAULT  # noqa: E402
from axon.features.dash_js_phone import JS_KEY, JS_PHONE, PHONE_CSS  # noqa: E402

from axon.features.dash_js_library import JS_LIBRARY, LIBRARY_CSS  # noqa: E402
from axon.features.dash_mobile_css import MOBILE_CSS, MOBILE_JS  # noqa: E402

APP_JS = '(() => {\n"use strict";\n' + JS_KEY + i18n_asset("i18n.js")[0] + JS_CORE + JS_MD + JS_FRAME + web_file("js/shell.js") + JS_CHAT + JS_CARDS + JS_FILES + JS_TERM + JS_WORKBENCH + JS_WORKBENCH_PANELS + JS_WORKBENCH_RAIL + JS_CONTEXT + web_file("js/panels.js") + JS_INSIGHTS + JS_SETTINGS + JS_PHONE + JS_TOOLS + JS_SUBAGENTS + JS_MANAGE + JS_MEMORY_EXTRA + JS_CMDCARDS + JS_WELCOME + JS_I18N + JS_TASKS + JS_COMPARE + JS_CHATX + JS_LIBRARY + JS_A11Y + JS_AGENTVER + JS_VAULT + MOBILE_JS + "\n})();\n"


def asset(name: str) -> tuple[str, str] | None:
    from axon.features import dashboard as d
    if name == "app.js":
        return APP_JS, "text/javascript; charset=utf-8"
    if name == "i18n.js" or name.startswith("i18n/"):
        return i18n_asset(name)
    if name == "appearance.js":
        return APPEARANCE_JS, "text/javascript; charset=utf-8"
    if name == "app.css":
        sheet = d.theme_css() + APP_CSS + APP_LAYOUT_CSS + APPEARANCE_CSS + DESIGN_CSS + WORKBENCH_CSS + CMDCARDS_CSS + COMPARE_CSS + WELCOME_CSS + I18N_CSS + TASKS_CSS + CHATX_CSS + LIBRARY_CSS + CONTEXT_CSS + PHONE_CSS + A11Y_CSS
        return sheet + type_overrides(sheet) + TYPE_TAIL + FINISH_CSS + lang_type_scale(sheet + FINISH_CSS) + MOBILE_CSS + web_file("css/tokens.css") + web_file("css/shell.css") + web_file("css/look.css"), "text/css; charset=utf-8"
    if name in ("icon.svg", "logo.svg"):
        svg = d.logo_svg()
        if name == "icon.svg":
            t, _ = d._theme_tokens()
            svg = svg.replace("var(--axon-primary, ", "var(--axon-primary, ")  # defaults already carry the brand colours
        return svg, "image/svg+xml"
    return None
