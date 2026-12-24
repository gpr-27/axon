"""Client script, part 3: Files (folder chooser, lazy tree, viewer with syntax colour and git, jailed editor)."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_FILES = web_file("js/files.js")

from axon.features.dash_js_formats import JS_FORMATS  # noqa: E402

JS_FILES = JS_FILES + JS_FORMATS
