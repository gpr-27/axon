"""
Pinned footer for a running turn.

While the agent works, the bottom rows of the terminal stay fixed: the same prompt as between the turns
(input.build_frame) with its menus, the permission mode, the status line and the list of what works, so
nothing moves when a turn starts or ends. The messages that wait for the agent stand above it.
Output keeps scrolling above them because the terminal's scroll region (DECSTBM) is limited to
the rows over the footer. Every write happens under ``OUTPUT_LOCK`` and brackets the cursor with
save/restore, so the renderer and spinner never see the footer.

Set ``AXON_PINNED_INPUT=0`` to turn it off.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any, Callable

from axon import platform as plat
from axon.ui.theme import CYAN, DARK_SLATE, GOLD, OUTPUT_LOCK, RST, display_width, glyph, sanitize, strip_ansi, truncate
from axon.ui.vscreen import apply_sgr, parse_cells, render_cells
from axon.ui.work_list import WorkList


def _plain(text: object) -> str:
    """Subagent text (model words, tool output) on one row, without terminal escapes."""
    return " ".join(sanitize(strip_ansi(str(text or ""))).split())


_SAVE, _RESTORE = "\0337", "\0338"
HINT = "Add a message · read between two steps · / commands · esc stops the turn"
_QUEUE_ROWS = 6                       # of the waiting messages, above the input
_QUEUE_BUTTONS = ("now", "edit", "up", "drop")


_ACTIVE: "PinnedFooter | None" = None


def wrap_drift(cols: int) -> int:
    """Rows the cursor moved down because the pinned rows below it re-wrapped after the window got narrower.

    xterm.js (VS Code's terminal and its forks) re-wraps every line on a resize and moves the cursor down by the
    rows that its lines BELOW the cursor gained, so a relative erase ("go up N rows") that was right a moment ago
    lands N rows too low. The footer knows the widths it painted; this is the offset to move back up first.
    Each resize is answered once (the live row that erases itself next takes it). 0 for terminals that keep the
    cursor with the text."""
    f = _ACTIVE
    if f is None or cols <= 0 or not _xterm_js():
        return 0
    if f._height and cols < f._size[0]:                     # not repainted at the new width yet
        return _drift(f, cols)
    pending, f._pending_drift = f._pending_drift, 0         # the footer repainted first: it kept the number
    return pending


def _redacted(text: str) -> str:
    """A waiting ``/keys set`` line without the key in it."""
    from axon.providers.keystore import redact_command_line
    return redact_command_line(text)


def _drift(f: "PinnedFooter", cols: int) -> int:
    """The rows gained by the rows this footer painted, now that the window has *cols* columns."""
    if cols >= f._size[0] or not _xterm_js():
        return 0
    return sum(max(0, -(-w // cols) - 1) for w in f._widths)


def _xterm_js() -> bool:
    """VS Code, Cursor, Windsurf and other editors that embed xterm.js set TERM_PROGRAM=vscode."""
    return os.environ.get("TERM_PROGRAM", "").lower() == "vscode"


def _cursor_cell(row: str, col: int) -> str:
    """*row* with the cell of the text cursor inverted: the terminal's own cursor is up in the answer."""
    cells = parse_cells(row)
    cells += [(" ", "")] * (col + 1 - len(cells))
    cells[col] = (cells[col][0] or " ", apply_sgr(cells[col][1], "7"))
    return render_cells(cells)


def enabled() -> bool:
    return (os.environ.get("AXON_PINNED_INPUT", "1") != "0" and sys.platform != "win32"
            and plat.is_interactive())


class PinnedFooter:
    def __init__(self, agent: Any, draft: Callable[[], str], interval: float = 0.5) -> None:
        self.agent = agent
        self._draft = draft
        self._interval = interval
        self._height = 0              # rows reserved at the bottom (0 = not installed)
        self._widths: list[int] = []  # display width of each painted row (to know how they re-wrap)
        self._pending_drift = 0       # rows the cursor drifted at the last narrowing, until a live row has used it
        self._size = (0, 0)
        self._active = False
        self._suspended = False
        self._stop = threading.Event()
        self._last_sample = 0.0
        self._wake = threading.Event()            # set by poke(): repaint now instead of at the next tick
        self._status: tuple[float, list[str]] = (0.0, [])     # when the status rows were read, the rows
        self._thread: threading.Thread | None = None
        self._out = sys.__stdout__
        self._notice = ""
        self._notice_until = 0.0
        self.work = WorkList(agent)               # the conversations and tasks under the prompt
        self.cursor = (0, 0)                      # where the text cursor is in the rows last built
        self._at = 0                              # row of the footer where the prompt begins
        self._work_at = -1                        # row of the prompt where that list begins
        self._history: dict[str, list[int]] = {}   # token totals over time, per subagent (the chart)

    # ── content ────────────────────────────────────────────────────────────
    def height(self) -> int:
        return self._height

    hint = HINT                                        # what stands in the prompt while nothing is typed
    clickable = False                                  # full screen: the queue rows, the prompt and the list take clicks
    queue_hits: dict[int, tuple[int, list[tuple[int, int, str]]]] = {}     # row -> (message id, [(from, to, action)])
    # set by the listener that reads the keys: "edit" on a waiting message, a click on the prompt, the prompt drawn
    on_edit: Callable[[int], None] | None = None
    on_click: Callable[[int, int], None] | None = None
    on_drag: Callable[[str], None] | None = None
    frame: Callable[[Any, list[str], tuple[int, int]], tuple[list[str], tuple[int, int]]] | None = None

    def click(self, row: int, col: int) -> bool:
        """A click on row *row*, column *col* of the footer: True when something there took it."""
        hit = self.queue_hits.get(row)
        op = next((op for lo, hi, op in hit[1] if lo <= col < hi), None) if hit else None
        if op == "edit" and self.on_edit is not None:
            self.on_edit(hit[0])
        elif op is not None:
            from axon.agent import queue_ops
            self.notice(queue_ops.apply(self.agent, op, hit[0])[1].replace(f" #{hit[0]}", ""))       # no number stands beside it
        elif self._work_at < 0 or not self.work.click(row - self._at - self._work_at):
            if row < self._at or self.on_click is None:
                return False
            self.on_click(row - self._at, col)
        self.refresh()
        return True

    def drag(self, start: tuple[int, int], end: tuple[int, int], done: bool) -> None:
        """The mouse went from one place of the footer to another with the button down: it selects in the prompt."""
        if self.on_drag is not None:
            self.on_drag(f"{plat.SELECT_PREFIX}{start[0] - self._at}:{start[1]}:{end[0] - self._at}:{end[1]}:{int(done)}")
            self.refresh()

    def _queue_rows(self, w: int) -> list[str]:
        """The messages that wait, as they were typed, and when they are read. What subagents and Axon itself sent is not
        among them: the list under the prompt shows it."""
        from axon.ui.input import layout_rows
        self.queue_hits = {}
        items = list(getattr(getattr(self.agent, "message_queue", None), "items", []) or [])
        mine = [it for it in items if getattr(it, "origin", "user") not in ("agent", "system")]
        if not mine:
            return []
        rows: list[str] = []
        buttons = "  ".join(_QUEUE_BUTTONS) if self.clickable else ""
        shown = mine[:_QUEUE_ROWS]
        for it in shown:
            lead = f"  {glyph('chevron')} " + ("(held, /q send) " if getattr(it, "held", False) else "")
            room = max(8, w - display_width(lead) - (len(buttons) + 2 if buttons else 0))
            words = (getattr(it, "draft", None) or (it.text,))[0]            # as it stood in the prompt: a pasted block is a chip
            text = layout_rows("\n".join(map(_plain, _redacted(words).splitlines())), room, 0)[0]
            most = max(1, _QUEUE_ROWS // len(shown))
            if len(text) > most:
                text = [*text[:most - 1], truncate(text[most - 1], room - 2) + " " + glyph("ellipsis")]
            row = f"{DARK_SLATE}{lead}{RST}{text[0]}{RST}"
            if buttons:
                col = max(display_width(lead) + display_width(text[0]) + 2, w - len(buttons))
                row += " " * (col - display_width(lead) - display_width(text[0])) + f"{DARK_SLATE}{buttons}{RST}"
                spots = []
                for op in _QUEUE_BUTTONS:
                    spots.append((col, col + len(op), op))
                    col += len(op) + 2
                self.queue_hits[len(rows)] = (it.id, spots)
            rows += [truncate(row, w)] + [f"{' ' * display_width(lead)}{r}" for r in text[1:]]
        more = f"{len(mine) - len(shown)} more \u00b7 " if len(mine) > len(shown) else ""
        rows.append(truncate(f"    {DARK_SLATE}{more}{self._when(mine)} \u00b7 up edits the last one \u00b7 /q lists them{RST}", w))
        return rows

    def _when(self, mine: list[Any]) -> str:
        """When the waiting messages are read."""
        state = getattr(self.agent, "steer_state", None)
        now = {"interrupt": "read at once", "tool": "read when the current tool finishes"}.get(state() if callable(state) else "", "read at the next step")
        kinds = {bool(getattr(it, "steer", True)) for it in mine}
        return now if kinds == {True} else "runs after this answer" if kinds == {False} else f"messages are {now}, the rest runs after this answer"

    def notice(self, text: str, secs: float = 3.0) -> None:
        """Say something for a moment under the prompt. Drawn by the footer's own thread: the caller may hold the lock
        of the prompt, which the drawing needs too."""
        self._notice, self._notice_until = text, time.monotonic() + secs
        self.poke()

    # ── agent selection / peek ─────────────────────────────────────────────
    @property
    def reply_to(self) -> str | None:
        """Id of the subagent whose conversation is open: what you type goes to it. A command reads nothing."""
        return getattr(self.work.reader(), "id", None)

    def nav(self, key: str, draft_empty: bool) -> bool:
        """Keyboard control of the list. True when the key was used."""
        used = self.work.nav(key, draft_empty)
        if self.work.said:
            self.notice(self.work.said)
            self.work.said = ""
        return used

    def _sample(self) -> None:
        from axon.ui.statusline import ordered_tasks
        for t in ordered_tasks(self.agent):
            hist = self._history.setdefault(t.id, [])
            hist.append(int(t.tokens_consumed or 0))
            del hist[:-60]

    def _peek_rows(self, task: Any, w: int, most: int) -> list[str]:
        """Live feed of one subagent: status, token-rate chart and its latest steps. For a command: what it prints."""
        from axon.ui.statusbar import generate_sparkline
        from axon.ui.theme import MINT, ROSE, SLATE, WHITE
        colour = {"running": GOLD, "completed": MINT}.get(task.status, ROSE)
        secs = (time.time() - task.start_time) if task.status == "running" and task.start_time else float(task.elapsed_s or 0.0)
        if getattr(task, "kind", "agent") != "agent":
            head = (f"  {CYAN}◂ esc{RST} {WHITE}{task.id}{RST} {SLATE}{_plain(task.title)}{RST} {colour}{task.state or task.status}{RST}"
                    f" {SLATE}· {int(secs // 60)}m {int(secs % 60):02d}s{RST}")
            return [truncate(r, w) for r in [head] + [f"  {SLATE}{_plain(line)}{RST}" for line in task.transcript()[-most:]]]
        hist = self._history.get(task.id, [])
        rate = [max(0, b - a) for a, b in zip(hist, hist[1:])][-40:]
        tok = int(task.tokens_consumed or 0)
        mark = "◐◓◑◒"[int(time.monotonic() * 6) % 4] + " " if task.status == "running" else ""
        rows = [truncate(f"  {CYAN}◂ esc{RST} {WHITE}{task.id}{RST} {SLATE}{_plain(task.agent_type)}{RST} {colour}{mark}{task.status}{RST}"
                         f" {SLATE}· {int(secs // 60)}m {int(secs % 60):02d}s · {task.steps}/{task.max_steps} steps · "
                         f"{task.tool_calls} tools · {tok / 1000:.1f}k tokens{RST}", w),
                f"  {SLATE}tokens/s{RST} {CYAN}{generate_sparkline(rate) or '·'}{RST}"]
        glyph = {"step": "◆", "tool": "▸", "result": "↳", "thinking": "…", "retry": "↻", "resume": "↻",
                 "error": "✗", "note": "✎"}
        entries = list(task.timeline)[-most:] or [{"kind": "step", "text": task.activity or task.title, "is_error": False}]
        for e in entries:
            c = ROSE if e.get("is_error") else SLATE
            rows.append(truncate(f"  {c}{glyph.get(e['kind'], '·')} {_plain(e['text'])}{RST}", w))
        if task.status != "running" and task.result_text:
            rows.append(truncate(f"  {MINT}result:{RST} {SLATE}{_plain(task.result_text)}{RST}", w))
        return rows

    def build(self, cols: int) -> list[str]:
        """The rows of the footer: at most half of the window. ``self.cursor`` tells where the text cursor is in them."""
        from axon.ui.input import PromptChrome
        w, room = max(10, cols - 1), max(6, plat.term_size()[1] // 2)
        try:
            above = self._queue_rows(w)
        except Exception:      # the prompt must show even if the queue cannot be listed
            above, self.queue_hits = [], {}
        if not self.clickable and room >= 12:
            above = ["", *above]             # between the text and the prompt; in full screen the text ends with an empty row
        chrome = PromptChrome(effort=str(getattr(getattr(self.agent, "settings", None), "effort", "") or ""),
                              notice=self._notice if time.monotonic() < self._notice_until else "")
        size = (cols, room - len(above))
        try:
            self.work.describe(chrome, (cols, 2 * size[1]))
            opened = None if self.clickable else self.work.task(self.work.viewing)
            if opened is not None:           # inline mode: its feed takes the place of the list
                chrome.work_rows = self._peek_rows(opened, w, max(2, size[1] - 8))
                self.work.hits = {}
        except Exception:
            pass
        chrome.hint = chrome.hint or self.hint
        lines, cursor = (self.frame or self._draft_frame)(chrome, self._status[1], size)
        self._at, self._work_at, self.cursor = len(above), chrome.work_at, (len(above) + cursor[0], cursor[1])
        return [truncate(r, w) for r in [*above, *lines]][:room]

    def _draft_frame(self, chrome: Any, status_rows: list[str], size: tuple[int, int]) -> tuple[list[str], tuple[int, int]]:
        """The prompt around a draft that is only known as text."""
        from axon.ui.input import EditorState, build_frame
        text = self._draft() or ""
        return build_frame(EditorState(mode=str(getattr(getattr(self.agent, "settings", None), "mode", "") or ""), buf=text, pos=len(text),
                                       status_rows=status_rows), chrome, size)

    # ── terminal plumbing (callers hold OUTPUT_LOCK) ───────────────────────
    def _write(self, text: str) -> None:
        try:
            self._out.write(text)
            self._out.flush()
        except Exception:
            pass

    def _install(self, rows: int, size: tuple[int, int]) -> None:
        cols, lines = size
        self._write("\n" * rows + f"\033[{rows}A" + _SAVE + f"\033[1;{lines - rows}r" + _RESTORE)
        self._height, self._size = rows, size

    def _remove(self) -> None:
        if not self._height:
            return
        cols, lines = self._size
        now = plat.term_size()
        if now != self._size:
            # The window changed size and the terminal moved its rows: the old positions may hold text of the answer
            # now. The cursor moved with its text, and everything under it is the footer.
            up = _drift(self, now[0])
            self._write(_SAVE + "\033[r" + _RESTORE + (f"\033[{up}A" if up else "") + "\033[J" + _RESTORE)
        else:
            clear = "".join(f"\033[{lines - self._height + 1 + i};1H\033[2K" for i in range(self._height))
            self._write(_SAVE + clear + "\033[r" + _RESTORE)
        self._height = 0

    def _paint_locked(self) -> None:
        if not self._active or self._suspended:
            return
        size = plat.term_size()
        if size[1] < 12:                       # too short a window: leave the terminal alone
            self._remove()
            return
        rows = self.build(size[0])[:size[1] // 2]    # the scroll region above must keep rows: never a region of <= 0 rows
        if self.cursor[0] < len(rows):
            rows[self.cursor[0]] = _cursor_cell(rows[self.cursor[0]], self.cursor[1])
        if self._height:
            self._pending_drift = _drift(self, size[0]) or self._pending_drift
        if len(rows) != self._height or size != self._size:
            self._remove()
            self._install(len(rows), size)
        cols, lines = self._size
        self._widths = [display_width(strip_ansi(r)) for r in rows]
        body = "".join(f"\033[{lines - self._height + 1 + i};1H\033[2K{row}" for i, row in enumerate(rows))
        self._write(_SAVE + body + _RESTORE)

    # ── lifecycle ──────────────────────────────────────────────────────────
    def start(self) -> None:
        global _ACTIVE
        self._read_status()
        with OUTPUT_LOCK:
            _ACTIVE = self
            self._active = True
            self._paint_locked()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="PinnedFooter")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        global _ACTIVE
        with OUTPUT_LOCK:
            self._active = False
            if _ACTIVE is self:
                _ACTIVE = None
            self._remove()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        self._thread = None

    def suspend(self) -> None:
        """Give the whole terminal back (approval prompts, pickers)."""
        with OUTPUT_LOCK:
            self._suspended = True
            self._remove()

    def resume(self) -> None:
        with OUTPUT_LOCK:
            self._suspended = False
            self._paint_locked()

    def poke(self) -> None:
        """Ask the footer thread to repaint soon (cheap; safe from the key-reading thread)."""
        self._wake.set()

    def _read_status(self) -> None:
        """The status rows of the waiting prompt, at most every 1.5 s. They may run the person's own status command,
        which can take a second: never call this while holding OUTPUT_LOCK."""
        from axon.ui.input import _status_rows
        now = time.monotonic()
        if now - self._status[0] > 1.5:
            self._status = (now, _status_rows(self.agent))

    def refresh(self) -> None:
        with OUTPUT_LOCK:
            self._paint_locked()

    def _run(self) -> None:
        while not self._stop.is_set():
            woke = self._wake.wait(0.15 if self.work.viewing and not self.clickable else self._interval)     # an open feed moves
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                if not woke and time.monotonic() - self._last_sample >= self._interval:
                    self._last_sample = time.monotonic()
                    self._sample()
                self._read_status()
                self.refresh()
            except Exception:
                pass
