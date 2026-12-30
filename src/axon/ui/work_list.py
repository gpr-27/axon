"""
The rows under the prompt: the main conversation, the subagents and everything else that works beside it.

    ● main                                                    click a row, or ↓ and enter
    ○ Explore  Read the marketplace module · Grep oauth              13s · ↓ 65.3k tokens
    ○ shell    Start the dev server · request 25 served                               13s

The filled dot is the conversation on screen. The rows and their keys are the same while Axon waits and while it works.
What has ended stays for a moment, so that one sees how it ended.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from axon import platform as plat
from axon.ui.subagent_monitor import _activity, _clock, _doing, _elapsed, _one_line, _pad, _shorten, _tok, can_message, stop_or_clear
from axon.ui.theme import BOLD, CYAN, ERROR, MUTED, RST, SUBTLE, SUCCESS, TEXT, glyph

ROWS = 6                 # listed at once, the main row apart
KEEP_ENDED_S = 30.0
MAIN = ""                # the id of the main conversation
_ENDED = {"completed": (SUCCESS, "done"), "exhausted": (MUTED, "step limit"), "cancelled": (MUTED, "stopped")}


def _sep() -> str:
    return f" {glyph('dot')} "


def _name(t: Any) -> str:
    return _one_line(getattr(t, "name", "")) or _one_line(t.agent_type) or "agent"


class WorkList:
    """The rows, which of them the keys are on, and the one whose conversation is on screen."""

    def __init__(self, agent: Any, console: Callable[[Any], None] | None = None) -> None:
        self.agent = agent
        self.focus: str | None = None       # id of the row the arrow keys are on
        self.hits: dict[int, str] = {}      # row of the drawn list -> id
        self.running = 0                    # how many run in the background, as last drawn
        self.said = ""                      # what the last key did, for the notice row
        self._peek = MAIN                   # inline mode, while a turn runs: the row whose feed stands here instead
        self._console = console             # inline mode, at the prompt: opens a row in the console
        self._noted: set[tuple[str, str]] = set()      # each row's state when it was last written down

    @property
    def viewing(self) -> str:
        from axon.ui.fullscreen import active
        screen = active()
        return screen.viewing if screen is not None else self._peek

    def tasks(self) -> list[Any]:
        """What runs or has just ended, subagents first. A row keeps its place when it ends."""
        from axon.ui.agent_panel import LIVE, ended_at, task_rows
        try:
            rows = task_rows(self.agent)
        except Exception:                 # changed by another thread while it was read: the next frame has it
            return []
        states = {(t.id, t.status) for t in rows}
        if states != self._noted:         # something started or ended: ~/.axon says so too (beside this thread, which draws)
            from axon.session import guide
            self._noted = states
            threading.Thread(target=guide.note, args=(self.agent, rows), name="axon-guide", daemon=True).start()
        now, viewing = time.time(), self.viewing
        listed = [t for t in rows if getattr(t, "kind", "agent") != "schedule"
                  and (t.status in LIVE or t.id == viewing or now - ended_at(t) < KEEP_ENDED_S)]
        return sorted(listed, key=lambda t: (getattr(t, "kind", "agent") != "agent", t.start_time or float("inf")))

    def task(self, ident: str) -> Any:
        """The work with that id, also after it has ended; None for the main conversation."""
        from axon.ui.agent_panel import task_rows
        return next((t for t in task_rows(self.agent) if t.id == ident), None) if ident else None

    def reader(self) -> Any:
        """The subagent that reads what is typed: the one on screen. None: the main conversation does."""
        task = self.task(self.viewing)
        return task if can_message(task) else None

    # ── drawing ────────────────────────────────────────────────────────────
    def describe(self, chrome: Any, size: tuple[int, int]) -> None:
        """Put the list, and who reads what is typed, into the *chrome* of a prompt in a window of *size*."""
        task = self.task(self.viewing)
        if task is None:
            self.back()                     # it went with its chat
        chrome.work_rows = self.rows(size[0] - 1, max(1, min(ROWS, size[1] // 2 - 8)))
        chrome.background = self.running
        name = f"{_name(task)}{_sep()}{_one_line(task.title)}" if task is not None else ""
        to = _name(task) if can_message(task) else "main"
        chrome.title = name
        chrome.hint = f"Message {to}{_sep()}enter sends it{_sep()}esc goes back to main" if task is not None else ""

    def rows(self, width: int, most: int = ROWS) -> list[str]:
        """The list as rows of at most *width* columns; none while there is only the main conversation."""
        self.hits = {}
        tasks = self.tasks()
        self.running = sum(1 for t in tasks if t.status == "running" and getattr(t, "background", True))    # not what the turn waits for
        ids = [t.id for t in tasks]
        if self.focus and self.focus not in ids or not tasks:
            self.focus = None
        if not tasks:
            return []
        at = self.focus or self.viewing
        first = min(max(0, (ids.index(at) if at in ids else 0) - most // 2), max(0, len(tasks) - most))
        shown = tasks[first:first + most]
        names = [_name(t) for t in shown]
        name_w = min(max(map(plat.str_width, names)), 18 if width >= 70 else 10)
        out, now = [self._main_row(width)], time.time()
        out += [self._row(t, _pad(name, name_w), width, now) for t, name in zip(shown, names)]
        self.hits = dict(enumerate([MAIN, *ids[first:first + most]]))
        if len(tasks) > len(shown):
            above, below = first, len(tasks) - first - len(shown)
            more = [f"{n} more {where}" for n, where in ((above, "above"), (below, "below")) if n]
            out.append(f"    {SUBTLE}{_sep().join([*more, '/tasks lists all'])}{RST}")
        return out

    def _lead(self, ident: str) -> tuple[str, str]:
        chosen, shown = ident == self.focus, ident == self.viewing
        mark = f"{CYAN}{BOLD}{glyph('prompt')}{RST} " if chosen else "  "
        dot = f"{TEXT}{glyph('tool')}{RST}" if shown else f"{SUBTLE}{glyph('circle')}{RST}"
        return f"{mark}{dot} ", f"{BOLD}{TEXT}" if shown else TEXT if chosen else MUTED

    def _main_row(self, width: int) -> str:
        from axon.ui.fullscreen import active
        lead, look = self._lead(MAIN)
        left = f"{lead}{look}main{RST}"
        if self.viewing:                     # what one would see there
            left += f"  {MUTED}{'working' if getattr(self.agent, 'busy', False) else 'waits for your next message'}{RST}"
        d = _sep()
        if self.focus is not None:
            hint = f"up/down move{d}enter opens{d}x stops{d}esc back"
        elif self.viewing:
            hint = "esc goes back to main"
        else:
            hint = "click a row, or down and enter" if active() is not None else "down and enter open one"
        gap = width - plat.str_width(left) - len(hint)
        return f"{left}{' ' * gap}{SUBTLE}{hint}{RST}" if gap >= 2 else left

    def _row(self, t: Any, name: str, width: int, now: float) -> str:
        lead, look = self._lead(t.id)
        d = _sep()
        clock = _clock(_elapsed(t, now))
        if t.status == "running":
            tokens = int(getattr(t, "tokens_consumed", 0) or 0)
            facts = clock + (f"{d}{glyph('down')} {_tok(tokens)} tokens" if tokens and width >= 60 else "")
            facts = f"{MUTED}{facts}{RST}"
        elif t.status in ("queued", "pending"):
            facts = f"{MUTED}waiting to start{RST}"
        else:
            color, word = _ENDED.get(t.status, (ERROR, "failed"))
            facts = f"{color}{word}{RST}{MUTED}{d}{clock}{RST}"
        room = width - plat.str_width(lead) - plat.str_width(name) - 2 - 2 - plat.str_width(facts)
        title = _shorten(_one_line(t.title) or t.id, max(0, room))
        left = f"{lead}{look}{name}{RST}  {look}{title}{RST}"
        doing = _activity(t) if t.status == "running" else _doing(t)[0] if t.status in ("completed", "error") else ""
        rest = room - plat.str_width(title) - len(d)
        if doing and rest >= 12 and doing != title:
            left += f"{SUBTLE}{d}{plat.truncate_ansi(doing, rest)}{RST}"
        return f"{left}{' ' * max(2, width - plat.str_width(left) - plat.str_width(facts))}{facts}"

    # ── keys and clicks ────────────────────────────────────────────────────
    def nav(self, key: str, draft_empty: bool) -> bool:
        """The arrow keys on the rows. True when the key was used."""
        ids = [MAIN, *(t.id for t in self.tasks())]
        if self.focus is None:
            if not draft_empty or key not in ("down", "esc", "left"):
                return False
            if key != "down":
                return self.back()
            if len(ids) < 2:
                return False
            here = ids.index(self.viewing) if self.viewing in ids else 0
            self.focus = ids[(here + 1) % len(ids)]
            return True
        at = ids.index(self.focus) if self.focus in ids else 0
        if key == "down":
            self.focus = ids[min(len(ids) - 1, at + 1)]
        elif key == "up":
            self.focus = ids[at - 1] if at else None
        elif key in ("enter", "right"):
            self.open(ids[at])
        elif key in ("esc", "left"):
            self.focus = None
        elif key == "x":
            self._stop(self.task(ids[at]))
        else:
            self.focus = None             # any other key goes back to typing
            return False
        return True

    def back(self) -> bool:
        """Back to the main conversation; False when it is on screen already."""
        if not self.viewing:
            return False
        self.open(MAIN)
        return True

    def open(self, ident: str) -> None:
        """Bring that conversation, or what a command prints, on screen."""
        from axon.ui.fullscreen import active
        self.focus = None
        screen = active()
        if screen is not None:
            screen.view(ident)
        elif self._console is None:
            self._peek = ident
        elif ident:
            self._console(self.task(ident))

    def click(self, row: int) -> bool:
        ident = self.hits.get(row)
        if ident is None:
            return False
        self.open(ident)
        return True

    def _stop(self, task: Any) -> None:
        if task is None:
            self.said = "esc stops the main conversation's turn"
            return
        self.said = stop_or_clear(self.agent, task)
        if getattr(task, "dismissed", False) and self.viewing == task.id:
            self.back()
