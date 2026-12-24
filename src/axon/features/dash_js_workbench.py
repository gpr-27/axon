"""Client script: the workbench. Side panels (Terminal, Files, Changes, Browser and a few more) that stack beside the chat,
the top-right toolbar, the chat title menu, the composer footer, and the Progress panel sections (Environment, Context,
Usage, Plan, Connectors, Changes). Text from the server is only ever put in with text nodes (h children), never innerHTML.
"""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_WORKBENCH = web_file("js/workbench.js")

JS_WORKBENCH_PANELS = web_file("js/workbench-panels.js")

JS_WORKBENCH_RAIL = web_file("js/workbench-rail.js")
