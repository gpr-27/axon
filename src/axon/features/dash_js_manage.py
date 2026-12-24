"""Client script: the Sessions and Usage pages with their controls, and the rename / export / delete menu on chat tabs
and the Chat page. Server side: dash_manage.py (routes under /api/manage/)."""

from axon.features.dash_web_files import web_file  # noqa: E402

JS_MANAGE = web_file("js/manage.js")
