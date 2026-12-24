"""Client script, part 3: per-tool result cards, desktop notifications, the suggested-next-prompt ghost text.

The card model (``axCardModel``) is pure data in, plain data out, so node can test it without a DOM. All tool text is
shown through text nodes (``h`` children / ``textContent``), never innerHTML, so nothing a tool prints is ever markup.
"""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_CARDS = web_file("js/cards.js")
