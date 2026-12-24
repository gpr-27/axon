"""Client script, part 3b: views for documents, spreadsheets, decks, notebooks, databases, archives and binaries.

Everything is built from text nodes (never innerHTML); the data comes from /api/file/extract, which is the same
extraction the Read tool uses."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_FORMATS = web_file("js/formats.js")
