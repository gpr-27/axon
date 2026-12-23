"""How a request that waits for the person learns that it does not have to wait any more.

The agent that asks puts its own question here for the time it waits: would the normal permission check let this call run
now? Whoever holds the request open asks it after a new rule was made, so nobody else has to guess what a rule covers."""
from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from contextvars import ContextVar

_ALLOWED_NOW: ContextVar[Callable[[], bool] | None] = ContextVar("axon_allowed_now", default=None)


@contextlib.contextmanager
def asking(allowed_now: Callable[[], bool]) -> Iterator[None]:
    token = _ALLOWED_NOW.set(allowed_now)
    try:
        yield
    finally:
        _ALLOWED_NOW.reset(token)


def allowed_now() -> Callable[[], bool] | None:
    """The question of the call that waits on this thread, or None when its asker did not leave one."""
    return _ALLOWED_NOW.get()
