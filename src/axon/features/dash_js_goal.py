"""The web chat's done-when goal: the GOAL block of a grader check and the goal chip in the composer footer.

``goalCheckEvent`` draws one block per check (per-criterion ✓/✗ with its one-line evidence or gap, round N of M, and the
grader's own model/tokens/cost on one line). ``goalChipDraw`` shows the active goal next to the mode button; its menu
shows the last verdict and clears the goal. Setting a goal is the ``/goal`` command typed in the composer.
Appended to the app script by ``dash_js_chatx``.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

GOAL_CSS = web_file("css/goal.css")

JS_GOAL = web_file("js/goal.js")
