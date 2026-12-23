"""The states a run, a message, a request and a tool call can be in, and the words the Agent Client Protocol has for them.

Axon's own states say more than ACP's. The functions at the end map them, so an ACP adapter is a translation."""
from __future__ import annotations

import hashlib
import json
from typing import Any

# ── runs ──
QUEUED, STARTING, RUNNING, WAITING, CANCELLING = "queued", "starting", "running", "waiting", "cancelling"
COMPLETED, FAILED, CANCELLED, INTERRUPTED = "completed", "failed", "cancelled", "interrupted"
LIVE = (QUEUED, STARTING, RUNNING, WAITING, CANCELLING)
ENDED = (COMPLETED, FAILED, CANCELLED, INTERRUPTED)
# INTERRUPTED is in no row: only recovery sets it, when the process that ran the turn is gone.
MOVES: dict[str, tuple[str, ...]] = {
    QUEUED: (STARTING, CANCELLING),
    STARTING: (RUNNING, FAILED, CANCELLING),
    RUNNING: (WAITING, COMPLETED, FAILED, CANCELLING),
    WAITING: (RUNNING, COMPLETED, FAILED, CANCELLING),
    CANCELLING: (CANCELLED,),
}

# ── messages ── (a "queued" message has not been given to the model)
INPUT_QUEUED, INPUT_STARTED, INPUT_DONE, INPUT_REMOVED = "queued", "started", "done", "removed"

# ── requests that wait for the person ──
PENDING, SELECTED, EXPIRED = "pending", "selected", "expired"        # and CANCELLED
ASK_REFUSALS = {"approval": "deny", "question": "skip", "elicit": "cancel"}

# ── tool calls ── (UNKNOWN: it had started when the process died, so nobody knows whether it finished)
TOOL_PENDING, TOOL_RUNNING, TOOL_COMPLETED, TOOL_FAILED, TOOL_UNKNOWN = "pending", "in_progress", "completed", "failed", "unknown"

# ── permission answers ── Axon's answer -> (ACP option kind, what the button says)
PERMISSION_OPTIONS: dict[str, tuple[str, str]] = {
    "once": ("allow_once", "Allow once"),
    "always": ("allow_always", "Always this session"),
    "rule": ("allow_always", "Always allow"),
    "deny": ("reject_once", "Deny"),
}


def permission_options(choices: tuple[str, ...] = tuple(PERMISSION_OPTIONS)) -> list[dict[str, str]]:
    return [{"optionId": c, "kind": PERMISSION_OPTIONS[c][0], "name": PERMISSION_OPTIONS[c][1]} for c in choices]


def permission_outcome(row: dict[str, Any]) -> dict[str, str]:
    """ACP's outcome of a settled request."""
    return {"outcome": "selected", "optionId": row["choice"]} if row["state"] == SELECTED else {"outcome": "cancelled"}


def session_state(run_states: list[str]) -> str:
    """ACP's state of a session with these runs: running, idle or requires_action."""
    if WAITING in run_states:
        return "requires_action"
    return "running" if any(s in LIVE and s != QUEUED for s in run_states) else "idle"


def tool_status(state: str) -> str:
    """ACP has no word for a call nobody knows the end of; it did not complete, so it is reported as failed."""
    return TOOL_FAILED if state == TOOL_UNKNOWN else state


def args_hash(name: str, args: Any) -> str:
    """What an answer is bound to: the tool and the exact arguments that were shown."""
    body = json.dumps([name, args], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()
