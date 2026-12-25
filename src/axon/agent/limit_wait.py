"""A usage limit that ends at a known time: offer the person to wait for it, then go on by itself.

Asked each time, and only where someone sits in front of the chat (terminal or page): never in ``-p`` runs, the SDK or a subagent."""
from __future__ import annotations

import time
from typing import Any

from axon import interruptible
from axon.errors import ToolError
from axon.providers.base import retry_event

LONGEST_OFFER_S = 24 * 3600
WAIT, STOP = "Wait", "Stop here"


def _words(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} minute{'' if minutes == 1 else 's'}" if minutes < 90 else f"{minutes // 60} h {minutes % 60:02d} min"


def offer(agent: Any, err: BaseException | None) -> bool:
    """True when the person chose to wait and the limit has ended: the same request can be sent again."""
    until = getattr(err, "reset_at", None)
    if not until or agent.is_subagent or getattr(agent, "person_present", False) is not True:
        return False
    left = until - time.time()
    if left > LONGEST_OFFER_S:
        return False
    at = time.strftime("%H:%M", time.localtime(until))
    from axon.tools.base import ToolContext
    try:
        ctx = ToolContext(workspace=agent.settings.workspace, file_state=agent.file_state, todos=agent.todos, settings=agent.settings, agent=agent)
        with agent.run_state.waiting():
            said = agent.registry.get("AskUserQuestion").run({"questions": [{
                "header": "Usage limit", "question": f"The provider's limit ends in {_words(left)}, at {at}. Wait and go on then?",
                "options": [{"label": WAIT, "description": f"Axon goes on by itself at {at}. Esc stops the wait."},
                            {"label": STOP, "description": "You can also choose another model with /model, then /retry."}]}]}, ctx)
    except ToolError:                    # dismissed, or nobody can answer here
        return False
    if not said.rstrip().endswith(f"-> {WAIT}"):
        return False
    agent.journal("limit_wait", {"until": until})
    agent._emit(retry_event(1, 1, max(0.0, until - time.time()), f"usage limit; going on at {at}, Esc stops the wait"))
    try:
        while time.time() < until:         # by the wall clock: it goes on while the computer sleeps
            interruptible.sleep(1.0)
    except KeyboardInterrupt:
        return False
    return True
