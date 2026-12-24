"""Client script: memory history / restore / redact and the Dream panel on the Memory page.
Server side: dash_memory_extra.py (routes under /api/manage/memory/)."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_MEMORY_EXTRA = web_file("js/memory-extra.js")
