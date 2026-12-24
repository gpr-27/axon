"""Client script: the Context Inspector (``#/context`` and ``#/context/<section>``).

Every row of the right-hand Context panel opens this page. It reads ``POST /api/insights/ctxinspect`` and shows exactly what
the model receives, section by section: the full text of each message, system block, tool definition, memory file, rule and
hook, with syntax colour, a token count and a plain sentence on what it does. Server text only ever goes in as text nodes
(``h`` children) or through the dashboard's escaping markdown renderer; the syntax colour reuses ``hlLine`` from Files.
"""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_CONTEXT = web_file("js/context.js")

CONTEXT_CSS = web_file("css/context.css")
