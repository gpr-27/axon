"""Client script, part 9: the Subagents list and the full view of one subagent.

It is appended after the tools script, so its ``viewAgents`` / ``viewAgent`` / ``subagentEvent`` replace the earlier,
simpler ones. A subagent transcript is drawn with the chat's own ``historyEntry`` / ``wireHistory`` / ``tailHistory`` /
``toggleAll``: the same step and tool components as the main chat, not a copy of them."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_SUBAGENTS = web_file("js/subagents.js")
