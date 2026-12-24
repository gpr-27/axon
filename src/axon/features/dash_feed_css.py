"""The look of the chat feed's parts: one timeline rail per turn, step nodes with a state, tool rows and the lane of calls
running in parallel, streaming text, the turn's usage summary, and the subagent fan-out board with its concurrency timeline.

Neutral gray with one teal accent (``--primary``/``--accent``), both themes through the tokens, motion that stops under
``prefers-reduced-motion``. It is appended to ``CHATX_CSS``; ``FINISH_CSS`` is served later, so these rules take a class or
two more of specificity instead of ``!important`` where they can.
"""

from axon.features.dash_web_files import web_file  # noqa: E402

FEED_CSS = web_file("css/feed.css")
