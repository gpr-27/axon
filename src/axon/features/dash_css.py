"""App-layout styles of the dashboard (sidebar frame, chat, files, shell, palette). Appended after the base styles."""

from axon.features.dash_web_files import web_file  # noqa: E402

APP_LAYOUT_CSS = web_file("css/app-layout.css")
