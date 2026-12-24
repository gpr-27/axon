"""Phone and tablet layer of the dashboard shell, loaded last so it wins over the desktop rules.

Root causes this fixes (real device, opened over the LAN):
  * iOS Safari zooms into any focused field whose font is under 16px, then leaves the page zoomed;
    every field is now 16px on touch and narrow screens, so focus never zooms.
  * 100vh and a bare viewport meta made the bars jump with the URL bar and the keyboard; the shell is
    now exactly one dynamic viewport tall and follows `visualViewport` while the keyboard is open.
  * menus, modals and the progress panel were desktop popovers; they are bottom sheets and slide-overs.
Colours come only from the existing theme tokens (neutral gray, one teal accent)."""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

MOBILE_CSS = web_file("css/mobile.css")

MOBILE_JS = web_file("js/mobile.js")
