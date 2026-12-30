"""
Pinned footer for a running turn.

While the agent works, the bottom rows of the terminal stay fixed: a rule, the input box (the
type-ahead draft), a rule, the permission mode, the status line and the agent roster. The rows and
their columns are those of the idle prompt (input.build_frame): nothing moves when a turn starts or ends.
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
from axon.ui.theme import BOLD, CYAN, DARK_SLATE, GOLD, LBLUE, OUTPUT_LOCK, RST, display_width, sanitize, strip_ansi, truncate


def _plain(text: object) -> str:
    """Subagent text (model words, tool output) on one row, without terminal escapes."""
    return " ".join(sanitize(strip_ansi(str(text or ""))).split())


_SAVE, _RESTORE = "\0337", "\0338"
_MAX_ROWS = 16
_QUEUE_ROWS = 4                       # waiting messages listed above the input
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


def _drift(f: "PinnedFooter", cols: int) -> int:
    """The rows gained by the rows this footer painted, now that the window has *cols* columns."""
    if cols >= f._size[0] or not _xterm_js():
        return 0
    return sum(max(0, -(-w // cols) - 1) for w in f._widths)


def _xterm_js() -> bool:
    """VS Code, Cursor, Windsurf and other editors that embed xterm.js set TERM_PROGRAM=vscode."""
    return os.environ.get("TERM_PROGRAM", "").lower() == "vscode"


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
        self._focus: int | None = None            # selected agent row (index into the roster order)
        self._peek: str | None = None             # subagent whose live feed is open
        self._history: dict[str, list[int]] = {}   # token totals over time, per subagent (the chart)

    # ── content ────────────────────────────────────────────────────────────
    def height(self) -> int:
        return self._height

    clickable = False                                  # full screen: the queue rows and the agent rows take clicks
    agent_hits: dict[int, str] = {}                    # row -> the agent it opens ('': the row that closes the open one)
    queue_hits: dict[int, tuple[int, list[tuple[int, int, str]]]] = {}     # row -> (message id, [(from, to, action)])
    on_edit: Callable[[int], None] | None = None

    def click(self, row: int, col: int) -> bool:
        """A click on row *row*, column *col* of the footer: True when it was on a queue button or an agent."""
        if row in self.agent_hits:
            self._peek, self._focus = self.agent_hits[row] or None, None
            self.refresh()
            return True
        hit = self.queue_hits.get(row)
        op = next((op for lo, hi, op in hit[1] if lo <= col < hi), None) if hit else None
        if op is None:
            return False
        if op == "edit" and self.on_edit is not None:
            self.on_edit(hit[0])
        else:
            from axon.agent import queue_ops
            self.notice(queue_ops.apply(self.agent, op, hit[0])[1])
        self.refresh()
        return True

    def _queue_rows(self, w: int) -> list[str]:
        """The waiting messages, one per row. What subagents and Axon itself sent is only counted: it is not yours."""
        self.queue_hits = {}
        items = list(getattr(getattr(self.agent, "message_queue", None), "items", []) or [])
        mine = [it for it in items if getattr(it, "origin", "user") not in ("agent", "system")]
        other = len(items) - len(mine)
        rows: list[str] = []
        if mine:
            when = "read at the next step" if any(getattr(it, "steer", True) for it in mine) else "runs after this answer"
            rows.append(truncate(f"  {CYAN}queued ({len(mine)}){RST} {DARK_SLATE}{when} \u00b7 "
                                 f"/q edit, up, down, drop, now{RST}", w))
        buttons = "  ".join(_QUEUE_BUTTONS) if self.clickable else ""
        for it in mine[:_QUEUE_ROWS]:
            label = f"  #{it.id} " + ("(held, /q send) " if getattr(it, "held", False) else "")
            room = max(8, w - display_width(label) - (len(buttons) + 2 if buttons else 0))
            text = truncate(_plain(it.text), room)
            row = f"{DARK_SLATE}{label}{RST}{text}{RST}"
            if buttons:
                col = max(display_width(label) + display_width(text) + 2, w - len(buttons))
                row += " " * (col - display_width(label) - display_width(text)) + f"{DARK_SLATE}{buttons}{RST}"
                spots = []
                for op in _QUEUE_BUTTONS:
                    spots.append((col, col + len(op), op))
                    col += len(op) + 2
                self.queue_hits[len(rows)] = (it.id, spots)
            rows.append(truncate(row, w))
        if len(mine) > _QUEUE_ROWS:
            rows.append(f"  {DARK_SLATE}+{len(mine) - _QUEUE_ROWS} more \u00b7 /q shows all{RST}")
        if other:
            rows.append(f"  {DARK_SLATE}{other} message{'s' if other > 1 else ''} from subagents or Axon waiting{RST}")
        return rows


    def notice(self, text: str, secs: float = 3.0) -> None:
        """Short message on the top rule (e.g. "copied 661 chars to clipboard")."""
        self._notice, self._notice_until = text, time.monotonic() + secs
        self.refresh()

    # ── agent selection / peek ─────────────────────────────────────────────
    @property
    def reply_to(self) -> str | None:
        """Id of the subagent whose feed is open: what you type goes to it. A command reads nothing."""
        return self._peek if getattr(self._open_task(), "kind", "agent") == "agent" else None

    def _open_task(self) -> Any:
        """The row whose feed is open, also after it has ended."""
        from axon.ui.agent_panel import task_rows
        return next((t for t in task_rows(self.agent) if t.id == self._peek), None) if self._peek else None

    def _order(self) -> list[Any]:
        """The work listed under the input bar: what runs in the background."""
        from axon.ui.statusline import running_tasks
        return running_tasks(self.agent)

    def nav(self, key: str, draft_empty: bool) -> bool:
        """Keyboard control of the agent rows. True when the key was used."""
        order = self._order()
        if self._focus is not None and self._focus >= len(order):
            self._focus = len(order) - 1 if order else None
        if self._peek is not None:
            if key in ("esc", "left"):
                self._peek = None
                self.refresh()
                return True
            return False
        if self._focus is None:
            if key == "down" and draft_empty and order:
                self._focus = 0
                self.refresh()
                return True
            return False
        if not order:
            self._focus = None
            return False
        if key == "down":
            self._focus = min(len(order) - 1, self._focus + 1)
        elif key == "up":
            self._focus = None if self._focus == 0 else self._focus - 1
        elif key in ("enter", "right"):
            self._peek = order[self._focus].id
        elif key in ("esc", "left"):
            self._focus = None
        elif key == "x":
            task = order[self._focus]
            mgr = getattr(self.agent, "subagents", None)
            if task.stop() if getattr(task, "kind", "agent") != "agent" else mgr is not None and mgr.cancel(task.id):
                self.notice(f"stopped {task.id}")
        else:
            self._focus = None            # any other key goes back to typing
            self.refresh()
            return False
        self.refresh()
        return True

    def _sample(self) -> None:
        from axon.ui.statusline import ordered_tasks
        for t in ordered_tasks(self.agent):
            hist = self._history.setdefault(t.id, [])
            hist.append(int(t.tokens_consumed or 0))
            del hist[:-60]

    def _peek_rows(self, task: Any, w: int) -> list[str]:
        """Live feed of one subagent: status, token-rate chart and its latest steps. For a command: what it prints."""
        from axon.ui.statusbar import generate_sparkline
        from axon.ui.theme import MINT, ROSE, SLATE, WHITE
        colour = {"running": GOLD, "completed": MINT}.get(task.status, ROSE)
        secs = (time.time() - task.start_time) if task.status == "running" and task.start_time else float(task.elapsed_s or 0.0)
        if getattr(task, "kind", "agent") != "agent":
            head = (f"  {CYAN}◂ esc{RST} {WHITE}{task.id}{RST} {SLATE}{_plain(task.title)}{RST} {colour}{task.state or task.status}{RST}"
                    f" {SLATE}· {int(secs // 60)}m {int(secs % 60):02d}s{RST}")
            return [truncate(r, w) for r in [head] + [f"  {SLATE}{_plain(line)}{RST}" for line in task.transcript()[-9:]]]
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
        entries = list(task.timeline)[-8:] or [{"kind": "step", "text": task.activity or task.title, "is_error": False}]
        for e in entries:
            c = ROSE if e.get("is_error") else SLATE
            rows.append(truncate(f"  {c}{glyph.get(e['kind'], '·')} {_plain(e['text'])}{RST}", w))
        if task.status != "running" and task.result_text:
            rows.append(truncate(f"  {MINT}result:{RST} {SLATE}{_plain(task.result_text)}{RST}", w))
        return rows

    def build(self, cols: int) -> list[str]:
        w, width = max(10, cols - 1), max(20, cols - 4)
        note = self._notice if time.monotonic() < self._notice_until else ""
        if note:
            tail = f" {truncate(note, max(8, width - 6))} "
            rule = f"{DARK_SLATE}{'─' * max(2, width - display_width(tail))}{RST}{LBLUE}{tail}{RST}"
        else:
            rule = f"{DARK_SLATE}{'─' * width}{RST}"
        draft = self._draft() or ""
        opened = self._open_task()                 # a finished one stays open
        if self._peek and opened is None:
            self._peek = None
        target = opened if getattr(opened, "kind", "agent") == "agent" else None      # who gets what is typed
        lead = f"{CYAN}{BOLD}[{target.id}] ❯{RST}" if target is not None else f"{CYAN}{BOLD}❯{RST}"
        if draft:
            text = draft.replace("\n", " ⏎ ")
            room = w - 7 - (len(target.id) + 4 if target is not None else 0)
            text = text if len(text) <= room else "…" + text[-(room - 1):]
            box = f"  {lead} {text}{CYAN}▏{RST}"
        elif target is not None:
            box = f"  {lead} {DARK_SLATE}type a message for {target.id} · enter sends it · esc back{RST}"
        else:
            box = f"  {lead} {DARK_SLATE}type to queue a message · enter sends it between steps{RST}"
        try:
            above = self._queue_rows(w)
        except Exception:      # the input box must show even if the queue cannot be listed
            above, self.queue_hits = [], {}
        rows = [*above, f"  {rule}", truncate(box, w), f"  {DARK_SLATE}{'─' * width}{RST}"]
        self.agent_hits = {}
        try:
            from axon.ui.input import PromptChrome, status_line
            from axon.ui.statusline import agent_panel_rows
            settings = getattr(self.agent, "settings", None)
            rows.append(truncate(status_line(getattr(settings, "mode", ""), PromptChrome(effort=getattr(settings, "effort", "")), width), w))
            rows += [truncate(r, w) for r in self._status[1]]
            at = len(rows)
            if opened is not None:
                self.agent_hits = {at: ""}
                rows += self._peek_rows(opened, w)
            else:
                hits: list[tuple[int, str]] = []
                rows += agent_panel_rows(self.agent, w, max_rows=4, selected=self._focus, row_ids=hits, arrow_keys=True)
                self.agent_hits = {at + row: tid for row, tid in hits}
        except Exception:
            pass
        return rows[:_MAX_ROWS]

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
        rows = self.build(size[0])
        if size[1] < 12:                       # too short a window: leave the terminal alone
            self._remove()
            return
        rows = rows[:max(3, size[1] // 2)]     # the scroll region above must keep rows: never a region of <= 0 rows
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
        """The status rows of the idle prompt, at most every 1.5 s. They may run the person's own status command, which
        can take a second: never call this while holding OUTPUT_LOCK."""
        from axon.ui.statusline import prompt_status_rows
        now = time.monotonic()
        if now - self._status[0] > 1.5:
            self._status = (now, prompt_status_rows(self.agent, plat.term_size()[0]))

    def refresh(self) -> None:
        with OUTPUT_LOCK:
            self._paint_locked()

    def _run(self) -> None:
        while not self._stop.is_set():
            animating = bool(self._order()) if self._height else False   # running agents: redraw at ~7 fps
            woke = self._wake.wait(0.15 if animating else self._interval)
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
