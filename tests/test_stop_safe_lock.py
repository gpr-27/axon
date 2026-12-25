"""A stop may land anywhere in a thread. Whatever it interrupts, a shared lock must be free afterwards, or everyone else
(the session files, the subagents, the provider) waits for ever."""
from __future__ import annotations

import ctypes
import random
import threading
import time

from axon.agent.state import StopSafeLock


def test_a_stop_never_leaves_the_lock_taken() -> None:
    stuck = 0
    for _ in range(60):
        lock, n = StopSafeLock(), [0]

        def work() -> None:
            try:
                while True:
                    with lock:
                        n[0] += 1
            except KeyboardInterrupt:
                pass
        thread = threading.Thread(target=work)
        thread.start()
        time.sleep(random.random() * 0.003)
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident or 0), ctypes.py_object(KeyboardInterrupt))
        thread.join()
        stuck += not lock.acquire(timeout=0.2)
    assert stuck == 0
