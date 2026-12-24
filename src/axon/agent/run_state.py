"""The state of the turn an agent is running, in the run states and moves of ``axon.runtime.states``.

running <-> waiting (for an approval); either may go to cancelling (Stop was asked). A turn ends completed or failed,
and a cancelling one ends cancelled. ``interrupted`` is never set here: only runtime recovery uses it."""
from __future__ import annotations

import contextlib
import logging
import threading
from typing import Iterator

from axon.runtime import states as S

_log = logging.getLogger("axon.agent")
FAILED_STOPS = frozenset({"error", "blocked", "budget_exceeded", "token_budget", "max_iterations", "loop"})


class IllegalMove(RuntimeError):
    pass


class RunState:
    strict = False      # the tests set it: an illegal move raises there, and is only logged for a person

    def __init__(self) -> None:
        self.state = S.RUNNING
        self._lock = threading.RLock()      # reentrant: Stop can arrive as a signal on the turn's own thread

    def to(self, new: str) -> None:
        with self._lock:
            if new not in S.MOVES.get(self.state, ()):
                if self.strict:
                    raise IllegalMove(f"{self.state} -> {new}")
                _log.warning("illegal run state move %s -> %s", self.state, new)
                return
            self.state = new

    @contextlib.contextmanager
    def waiting(self) -> Iterator[None]:
        """Waiting for the person while the block runs. A Stop that arrives meanwhile is kept."""
        with self._lock:
            moved = self.state == S.RUNNING
            if moved:
                self.to(S.WAITING)
        try:
            yield
        finally:
            with self._lock:
                if moved and self.state == S.WAITING:
                    self.to(S.RUNNING)

    def cancel(self) -> None:
        """Stop was asked. A turn that already ended stays as it ended."""
        with self._lock:
            if self.state in (S.RUNNING, S.WAITING):
                self.to(S.CANCELLING)

    def finish(self, stop_reason: str, error: BaseException | None = None) -> None:
        with self._lock:
            if isinstance(error, KeyboardInterrupt) or stop_reason == "interrupted":
                self.cancel()
            if self.state == S.CANCELLING:
                self.to(S.CANCELLED)
            else:
                self.to(S.FAILED if error is not None or stop_reason in FAILED_STOPS else S.COMPLETED)
