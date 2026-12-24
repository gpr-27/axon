"""Client script: saved prompts (the library dialog, the # list in the message box, the fill-in form) and the
checkpoint timeline that sits in the Changes panel.

Everything from the server goes in as text nodes (``h`` children); nothing is put in with innerHTML. The data
comes from /api/library/* (dash_library.py), which reads the same prompt_library and checkpoint_view modules
the terminal's /prompt and /rewind use.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

JS_LIBRARY = web_file("js/library.js")

LIBRARY_CSS = web_file("css/library.css")
