"""Extensions > Agents > Versions panel (history, diff, roll back, pin). Server text only goes in as text nodes.
Reading works everywhere; rollback and pin are refused by the server on the phone listener (a note says so)."""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

JS_AGENTVER = web_file("js/agentver.js")
