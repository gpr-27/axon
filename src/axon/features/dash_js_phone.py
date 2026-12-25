"""Pages and page code for signing in and for phones: the page key, the pairing page, the signed-out page, the app
manifest, and the "Open on your phone" dialog with the list of paired phones.

:func:`public` is everything the server gives to somebody who is not signed in. Keep it free of anything about this
computer, its project or its user.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

import json
from pathlib import Path

HTML, JS, CSS = "text/html; charset=utf-8", "text/javascript; charset=utf-8", "text/css; charset=utf-8"

# ─── before sign-in ─────────────────────────────────────────────────────────

_SHELL = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>{title}</title>
<link rel="icon" type="image/svg+xml" href="/static/icon.svg">
<link rel="apple-touch-icon" href="/static/icon-180.png">
<link rel="manifest" href="/static/manifest.webmanifest">
<link rel="stylesheet" href="/static/signin.css">
{script}</head><body><main>
{body}
</main></body></html>
"""

_PAIR_FORM = """<form id="pair" novalidate>
<label for="code">Code from the computer</label>
<input id="code" name="code" autocomplete="off" autocapitalize="characters" autocorrect="off" spellcheck="false" maxlength="16" placeholder="10 letters and digits">
<label for="name">Name for this phone</label>
<input id="name" name="name" autocomplete="off" maxlength="40">
<button class="go" type="submit">Pair this phone</button>
</form>
<div id="match" hidden><p>On the computer, press <b>Allow</b> only if it shows this phone's name and the same six digits:</p>
<p id="digits" aria-live="polite"></p></div>
<p id="say" role="status" aria-live="polite"></p>
<noscript><p>This page needs JavaScript to pair the phone.</p></noscript>"""

_HOW = (
    "<p id=\"how\">Scan the QR code the computer shows, or type its code here. To get one, type <code>/phone</code> in Axon in the terminal, "
    "or choose More, then Open on your phone, in Axon's web page.</p>\n")
PAIR_PAGE = _SHELL.format(title="Axon: pair this phone", script='<script src="/static/pair.js" defer></script>\n',
                          body="<h1>Pair this phone with Axon</h1>\n" + _HOW + _PAIR_FORM)
PHONE_SIGNED_OUT = _SHELL.format(title="Axon: signed out", script='<script src="/static/pair.js" defer></script>\n', body=(
    "<h1>This phone is signed out</h1>\n<p>It is not paired yet, was not used for a week, or was signed out on the computer.</p>\n") + _HOW + _PAIR_FORM)
SIGNED_OUT = _SHELL.format(title="Axon: signed out", script="", body=(
    "<h1>This tab is signed out</h1>\n<p>Type <code>/open</code> inside Axon, press Enter where <code>axon open</code> is running, "
    "or run <code>axon open</code> again. That opens a new link, which signs this browser in.</p>"))

_SIGNIN_CSS = web_file("css/signin.css")

PAIR_JS = web_file("js/pair.js")

MANIFEST = json.dumps({"id": "/", "name": "Axon", "short_name": "Axon", "start_url": "/", "scope": "/", "display": "standalone",
                       "background_color": "#0B1117", "theme_color": "#0B1117",
                       "icons": [{"src": f"/static/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p}
                                 for n in (192, 512) for p in ("any", "maskable")]})


def signed_out_page(phone: bool) -> bytes:
    return (PHONE_SIGNED_OUT if phone else SIGNED_OUT).encode("utf-8")


def public(route: str, phone: bool) -> tuple[bytes, str] | None:
    """(body, type) of what anybody may load before signing in; None for everything else."""
    if route in ("/favicon.ico", "/static/icon.svg"):
        from axon.features import dashboard_web as web
        return web.asset("icon.svg")[0].encode("utf-8"), "image/svg+xml"  # type: ignore[index]
    if route in ("/static/icon-180.png", "/static/icon-192.png", "/static/icon-512.png"):
        return (Path(__file__).parent / "icons" / route.rsplit("/", 1)[1]).read_bytes(), "image/png"
    if route == "/static/manifest.webmanifest":
        return MANIFEST.encode("utf-8"), "application/manifest+json"
    if route == "/static/signin.css":
        from axon.features import dashboard as d
        return (d.theme_css() + _SIGNIN_CSS).encode("utf-8"), CSS
    if phone and route == "/pair":
        return PAIR_PAGE.encode("utf-8"), HTML
    if phone and route == "/static/pair.js":
        return PAIR_JS.encode("utf-8"), JS
    return None


# ─── the page: its key, and what a phone may do ─────────────────────────────

# First in the bundle. A browser sends the cookie of 127.0.0.1 to every port, so the cookie alone is not enough for the
# API: this key is kept in localStorage, which is separate for each port, and goes along with every request of the page.
JS_KEY = web_file("js/key.js")

JS_PHONE = web_file("js/phone.js")

PHONE_CSS = web_file("css/phone.css")

__all__ = ["public", "signed_out_page", "JS_KEY", "JS_PHONE", "PHONE_CSS"]
