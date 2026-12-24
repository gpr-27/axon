"""Appearance: the preference store and its CSS, shared by the Settings page.

``APPEARANCE_JS`` is served on its own as /static/appearance.js and loaded in <head>, so the saved theme,
fonts and sizes are on the root element before the first paint. It exposes ``window.AxonAppearance``;
the Settings tab (dash_js_settings.py) only draws controls for it.

Root custom properties it sets: --font-ui, --font-response, --font-code, --size-response, --size-code,
--measure-chat. Fonts are never bundled or fetched: only fonts already installed are used.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

APPEARANCE_JS = web_file("js/appearance.js")

APPEARANCE_CSS = web_file("css/appearance.css")
