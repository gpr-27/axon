"""
Drives the real ``axon`` CLI in full-screen mode through a pseudo-terminal and a terminal emulator.

:class:`Emulator` is the emulator of the click-to-expand suite, plus the terminal modes the full-screen mode must
switch off again. :class:`FullPty` finds what a person would click by looking at the screen, and sends the same SGR
mouse reports a terminal sends.
"""
from __future__ import annotations

import codecs
import fcntl
import os
import re
import struct
import termios
import time
from pathlib import Path
from typing import Any, Callable

from harness import AxonEnv
from test_e2e_d_click_expand import MiniTerm
from test_e2e_d_helpers import Pty

MOUSE_MODES = (1000, 1002, 1003, 1006, 1015)
CLEAN = {"alt": False, "mouse": [], "cursor": True, "paste": False}


class Emulator(MiniTerm):
    def __init__(self, rows: int, cols: int, answer: Callable[[str], None]) -> None:
        super().__init__(rows, cols, answer)
        self.modes: dict[int, bool] = {25: True}

    def _csi(self, params: str, final: str) -> None:
        if params.startswith("?") and final in "hl":
            for p in params[1:].split(";"):
                if p.isdigit():
                    self.modes[int(p)] = final == "h"
        super()._csi(params, final)

    def resize(self, rows: int, cols: int) -> None:
        self.grid = [(row + [" "] * cols)[:cols] for row in (self.grid + [[" "] * cols for _ in range(rows)])[:rows]]
        self.h, self.w = rows, cols
        self.r, self.c = min(self.r, rows - 1), min(self.c, cols - 1)

    def state(self) -> dict[str, Any]:
        return {"alt": self.alt, "mouse": [m for m in MOUSE_MODES if self.modes.get(m)],
                "cursor": self.modes.get(25, True), "paste": self.modes.get(2004, False)}


class FullPty(Pty):
    def __init__(self, args: list[str], env: dict[str, str], cwd: Path, rows: int = 34, cols: int = 110,
                 command: list[str] | None = None, **kw: Any) -> None:
        self.term: Any = None
        self._fed = 0
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        super().__init__(args, env, cwd, rows=rows, cols=cols, command=command, **kw)
        self.term = Emulator(rows, cols, self.send)

    def _pump(self, timeout: float) -> bool:
        got = super()._pump(timeout)
        if self.term is not None and len(self._raw) > self._fed:
            chunk, self._fed = self._raw[self._fed:], len(self._raw)
            self.term.feed(self._decode(chunk))
        return got

    # ── looking ─────────────────────────────────────────────────────────
    def rows(self) -> list[str]:
        return self.term.rows()

    def text(self) -> str:
        return "\n".join(self.rows())

    def until(self, what: Any, timeout: float = 15.0, gone: bool = False) -> str:
        """Wait until the regex (or predicate) holds for the visible screen; ``gone``: until it does not."""
        ok = what if callable(what) else (lambda: re.search(what, self.text()) is not None)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self._pump(0.05)
            if bool(ok()) != gone:
                return self.text()
        raise AssertionError(f"{'still there' if gone else 'not seen'} after {timeout}s: {what!r}\n{self.text()}")

    def settle(self, quiet: float = 0.25) -> str:
        self.drain(quiet)
        return self.text()

    def row_of(self, pattern: str) -> int:
        """1-based row of the first visible row that matches."""
        for i, row in enumerate(self.rows(), 1):
            if re.search(pattern, row):
                return i
        raise AssertionError(f"no row matches {pattern!r}\n{self.text()}")

    # ── acting ──────────────────────────────────────────────────────────
    def click(self, pattern: str, x: int = 12) -> int:
        y = self.row_of(pattern)
        self.send(f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m")
        return y

    def wheel(self, up: bool, times: int = 1) -> None:
        self.send(f"\x1b[<{64 if up else 65};20;5M" * times)

    def resize(self, rows: int, cols: int) -> None:
        self.settle()
        self.term.resize(rows, cols)
        fcntl.ioctl(self._master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def ask(self, text: str) -> None:
        self.send(text)
        self.until(re.escape(text.lstrip("!")[-20:]))
        time.sleep(0.1)
        self.send("\r")

    def idle(self, timeout: float = 25.0) -> str:
        """The idle prompt is showing."""
        return self.until(r"❯ Ask anything", timeout=timeout)

    def echo_on(self) -> bool:
        return bool(termios.tcgetattr(self._master)[3] & termios.ECHO)


def open_full(env: AxonEnv, args: tuple[str, ...] = ("--mode", "bypass"), extra: dict[str, str] | None = None,
              **kw: Any) -> FullPty:
    s = FullPty(list(args), {**env.env, "AXON_NO_TIPS": "1", "AXON_TERMINAL_MODE": "fullscreen", **(extra or {})},
                env.workspace, **kw)
    try:
        s.idle()
    except BaseException:
        s.close()
        raise
    return s


def save_screen(s: FullPty, name: str) -> None:
    """Keep a rendered screen for a person to look at (only when a folder is named)."""
    folder = os.environ.get("AXON_SAVE_SCREENS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        (Path(folder) / f"{name}.txt").write_text(s.text() + "\n", encoding="utf-8")
