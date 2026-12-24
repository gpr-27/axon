"""A small, safe Markdown formatter for text as it streams, so a reply looks finished while it is still arriving.
Everything is escaped first; only http(s) links become links."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_MD = web_file("js/md.js")
