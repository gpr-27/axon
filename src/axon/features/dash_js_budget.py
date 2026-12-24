"""Web side of the spend cap and the notification sinks: the remaining-budget chip, the 'Raise budget' action when the
work is paused, and in-page alerts for events the page has no other signal for. Appended to the app script by
``dash_js_chatx``. The page only ever shows the one-line summaries the server already redacted.

iOS Safari delivers no web push unless the page is an installed app, so the promise here is only what works with the
tab open: a notice in the page, a changed tab title, and a browser notification where the browser allows one.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

BUDGET_CSS = web_file("css/budget.css")

JS_BUDGET = web_file("js/budget.js")
