"""Client script and CSS for command cards: the card frame and its blocks, the composer's slash popup and the
Commands page rows. Everything is built with text nodes; the only innerHTML is the server-escaped ANSI output of a
command that has no structured card (it appears inside the same frame)."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_CMDCARDS = web_file("js/cmdcards.js")

CMDCARDS_CSS = web_file("css/cmdcards.css")
