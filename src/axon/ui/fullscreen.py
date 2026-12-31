"""
Full-screen mode: Axon owns the window (the default where the terminal can do it; ``terminal_mode = "inline"`` or
``/fullscreen off`` turns it off).

The timeline fills the window, the prompt box and the status line stay at the bottom, and the mouse
works all the time: a click opens or closes a tool call, a thinking block, a subagent or a long
output where it stands, the wheel scrolls, a drag copies text. The keyboard does the same (Ctrl+O).

How it fits together
- Everything Axon prints goes to ``sys.stdout``. Here that is :class:`_Stdout`, which writes into a
  :class:`~axon.ui.vscreen.Page` in memory instead of the terminal, so the renderer, the spinner and
  every command work unchanged and nothing can corrupt the screen.
- The prompt and all menus draw through ``picker.LiveFrame``; those frames become the panel at the
  bottom. During a turn the panel is the pinned footer (:class:`ScreenFooter`).
- One thread (:meth:`Screen._paint_loop`) draws the visible part of the page, the panel and one hint
  row, and writes only the rows that changed.
- Keys come through ``platform.read_key``. The screen takes the mouse and scroll keys out before the
  prompt, a menu or the running turn sees them.
- An opened block is drawn by the transcript viewer's :class:`~axon.ui.transcript_view.Layout`. A call can be
  opened while it runs: its rows in the spinner's live area carry its uid (``render._row_tag``).

The terminal is put back (mouse off, alternate screen left, cursor shown, cooked mode) on exit, on an
exception, on SIGTERM and SIGHUP, and around Ctrl+Z; an ``atexit`` hook covers the rest.
"""
from __future__ import annotations

import atexit
import builtins
import contextlib
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Any, Callable, Iterator, NamedTuple

from axon import platform as plat
from axon.ui import screen_log
from axon.ui import theme as T
from axon.ui.footer import PinnedFooter
from axon.ui.task_view import Row, TaskView, folded
from axon.ui.transcript_view import Layout, Node
from axon.ui.vscreen import HOT_ROWS, Line, Page, apply_sgr, parse_cells, plain, render_cells

MIN_COLS, MIN_ROWS = 40, 12
MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1006h"       # clicks and wheel, drags, SGR coordinates
MOUSE_OFF = "\x1b[?1006l\x1b[?1002l\x1b[?1000l"
ENTER = "\x1b[?1049h\x1b[0m\x1b[2J\x1b[H\x1b[?25l\x1b[?2004h"
LEAVE = "\x1b[?2026l\x1b[?2004l" + MOUSE_OFF + "\x1b[r\x1b[0m\x1b[?1049l\x1b[?25h"
FRAME_S = 0.04               # at most 25 frames a second
GLIDE_S = 0.016              # ... and 60 while the wheel turns
PICKED_S = 1.0               # how long copied text stays marked
# Threads that print beside the turn: their rows do not belong to the block the renderer is drawing.
_SIDE_THREADS = frozenset({"axon-spinner", "InFlightInputListener", "InstantCommand"})
_NO_MOUSE_TERMS = ("dumb", "unknown", "linux", "ansi", "cons25", "vt")
_SCREEN: "Screen | None" = None


# ─── when it can run ────────────────────────────────────────────────────────

_BATCH_HEAD = re.compile(r"[ │|]*(▣.*)?$")


def _env_on(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no", "off")


def unsupported() -> str:
    """Why this terminal gets the inline mode; "" when full screen works here."""
    if plat.IS_WINDOWS or not plat.HAS_TERMIOS:
        return "full screen is not available on Windows consoles yet"
    if not plat.is_interactive():
        return "this is not an interactive terminal"
    term = os.environ.get("TERM", "").strip().lower()
    if not term or term.startswith(_NO_MOUSE_TERMS):
        return "this terminal has no mouse support"
    if _env_on("AXON_NO_MOUSE"):
        return "the mouse is turned off (AXON_NO_MOUSE)"
    if _env_on("AXON_SCREEN_READER") or _env_on("ACCESSIBILITY") or _env_on("SCREENREADER"):
        return "a screen reader reads the inline mode better"
    cols, rows = _size(1)
    if cols < MIN_COLS or rows < MIN_ROWS:
        return f"the window is too small (needs {MIN_COLS} columns and {MIN_ROWS} rows)"
    return ""


def _tmux_keeps_the_mouse() -> bool:
    """Inside tmux clicks and the wheel arrive only when its own ``mouse`` option is on."""
    if not os.environ.get("TMUX"):
        return False
    try:
        said = subprocess.run(["tmux", "show-options", "-gv", "mouse"], capture_output=True, text=True, timeout=1).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    return said.strip() != "on"


def wanted(settings: Any) -> bool:
    """Full screen is asked for, or not turned off where its mouse works, and this terminal can do it."""
    mode = str(getattr(settings, "terminal_mode", "auto")).lower()
    return mode != "inline" and not unsupported() and (mode == "fullscreen" or not _tmux_keeps_the_mouse())


def active() -> "Screen | None":
    return _SCREEN


def start(agent: Any) -> "Screen | None":
    """Take the terminal over (main thread). None when it is not possible here."""
    global _SCREEN
    if _SCREEN is not None:
        return _SCREEN
    if unsupported():
        return None
    screen = Screen(agent)
    _SCREEN = screen
    try:
        screen.open()
    except Exception:
        _SCREEN = None
        screen.close(summary=False)
        raise
    return screen


def stop(summary: bool = True) -> None:
    """Give the terminal back; the conversation is printed into the normal scrollback."""
    global _SCREEN
    screen, _SCREEN = _SCREEN, None
    if screen is not None:
        screen.close(summary=summary)


@contextlib.contextmanager
def output_block(title: str, keep: int = 0) -> Iterator[None]:
    """What is printed inside is one block: when it is long, a preview that a click opens. With *keep* only that many
    rows show until then, however short it is."""
    if _SCREEN is None:
        yield
        return
    from axon.ui.render import TranscriptEntry
    entry = TranscriptEntry("output", 0, title=title, status="running", keep=keep)
    _SCREEN.extra[entry.uid] = entry
    before = screen_log.current_tag
    screen_log.set_tag(entry.uid)
    try:
        yield
    finally:
        entry.status = "ok"
        screen_log.set_tag(before)


def passing(text: str) -> Callable[[], None] | None:
    """Print *text*, a question, and return what takes it out of the conversation again once it is answered.
    None in the inline mode, which cannot take back what it printed."""
    screen = _SCREEN
    if screen is None:
        sys.stdout.write(text)
        sys.stdout.flush()
        return None
    with T.OUTPUT_LOCK, screen.lock:
        first = screen.page.row + (screen.page.col > 0)          # a row that already has words is not the question's
        screen.write(text)
        mine = screen.page.lines[first:screen.page.row]

    def take_back() -> None:
        with screen.lock:
            screen.page.remove(mine)
            screen._epoch += 1
        screen._dirty.set()
    return take_back


def redraw(agent: Any, note: str = "") -> None:
    """The REPL wants the conversation drawn again: another chat was opened from the web page or the trace level
    changed (*note* says it), or Ctrl+L.
    A new window width needs nothing, the page refits itself."""
    screen = _SCREEN
    if screen is None:
        return
    if note.startswith(("Chat opened", "Trace level")):
        from axon.cli import _session_file
        if note.startswith("Chat opened"):
            screen.view("")
        sys.stdout.write("\x1b[2J\x1b[H\n")
        screen.show_history(agent.conversation, path=_session_file(agent, agent.session.active_session_id))
        print(f"  {T.MUTED}{note}{T.RST}\n")
    screen.repaint()


def footer_class() -> type[PinnedFooter] | None:
    return ScreenFooter if _SCREEN is not None else None


def _size(fd: int) -> tuple[int, int]:
    try:
        s = os.get_terminal_size(fd)
        return (s.columns or 80), (s.lines or 24)
    except (OSError, ValueError):
        return plat.term_size()


# ─── sys.stdout / sys.stderr ────────────────────────────────────────────────

class _Stdout:
    """``sys.stdout`` (and ``sys.stderr``) while the screen is up: writes into the page. Everything else (fileno,
    isatty, encoding) is the real stream's."""

    def __init__(self, real: Any, screen: "Screen") -> None:
        self._real = real
        self._screen = screen

    def write(self, s: str) -> int:
        if s:
            self._screen.write(s)
        return len(s)

    def writelines(self, rows: Any) -> None:
        for r in rows:
            self.write(r)

    def flush(self) -> None:
        pass

    def __getattr__(self, item: str) -> Any:
        return getattr(self._real, item)


class ScreenFooter(PinnedFooter):
    """The pinned footer of a running turn, drawn as the bottom panel of the screen instead of with a scroll region."""

    clickable = True

    def _paint_locked(self) -> None:
        screen = _SCREEN
        if screen is None or not self._active or self._suspended:
            return
        rows = self.build(plat.term_size()[0])
        self._height = len(rows)
        screen.footer_owner = self
        screen.set_footer(rows, self.cursor)

    def _remove(self) -> None:
        self._height = 0
        if _SCREEN is not None:
            _SCREEN.set_footer(None)


def typed(keys: list[str]) -> str:
    """The text that keys make which no editor has read yet."""
    out = ""
    for key in keys:
        if key.startswith(plat.PASTE_PREFIX):
            out += T.sanitize(key[len(plat.PASTE_PREFIX):])
        elif key in ("enter", "ctrl-j"):
            out += "\n"
        elif key == "backspace":
            out = out[:-1]
        elif key == "ctrl-u":
            out = ""
        elif len(key) == 1 and key >= " ":
            out += key
    return out


class Panel(NamedTuple):
    owner: Any
    rows: list[str]
    cursor: tuple[int, int] | None


# ─── the screen ─────────────────────────────────────────────────────────────

class Screen:
    def __init__(self, agent: Any = None, fd: int | None = None) -> None:
        self.footer_owner: ScreenFooter | None = None
        self.agent = agent
        self.fd = os.dup(sys.__stdout__.fileno()) if fd is None else fd
        self.cols, self.height = _size(self.fd)
        self.lock = threading.RLock()            # the page and the view
        self._tty = threading.RLock()            # what is written to the terminal; taken last, never before `lock`
        self.page = Page(self.cols, self.height, self._current_tag, self._is_spinner, self._control)
        self.layout = Layout(getattr(agent, "tools", None))
        self.extra: dict[int, Any] = {}          # blocks that are not in the renderer's transcript (restored sessions, !cmd)
        self.toggled: set[int] = set()           # blocks shown in their other form
        self._behind: set[int] = set()           # ... whose work goes on in the background: redrawn as it does
        self.viewing = ""                        # id of the background work on screen; "" for the main conversation
        self.task_view: TaskView | None = None
        self._views: dict[str, TaskView] = {}    # those seen so far: what was opened in one is open when one comes back
        self._placed = ""                        # what the next four are about: `viewing`, or "" while a question is open
        self.top = 0
        self.follow = True
        self._anchor: tuple[Any, int] | None = None
        self._seen = (0, 0)                      # how much there was, and how many answers, when the view last was at the end
        self._jump: tuple[int, int, int] | None = None     # window row and columns of "Jump to bottom" while it is shown
        self._places: dict[str, tuple[int, bool, Any, tuple[int, int]]] = {}      # ... of what is not on screen now
        self._wheel = 0                          # rows the wheel still has to move the view, a few in each frame
        self._epoch = 0
        self._cold: tuple[Any, int, list[Row], set[int]] = (None, 0, [], set())
        self._rows: list[Row] = []
        self._body_h = 1
        self.panel: Panel | None = None
        self.footer: tuple[list[str], tuple[int, int] | None] | None = None      # the prompt under a running turn
        self._linger: tuple[list[str], float] = ([], 0.0)
        self._idle_prompt = PinnedFooter(agent, lambda: typed(list(self._kept)))
        self._resting: tuple[list[str], tuple[int, int]] | None = None           # the prompt while a command runs
        self._rest_key: tuple[int, int] = (0, 0)
        self.browsing = False
        self.sel: int | None = None
        self.selecting = False                   # the mouse is the terminal's for a moment
        self._press: tuple[int, int] | None = None     # (row, column) in the page where the button went down
        self._drag: tuple[int, int] | None = None
        self._cut = 0                                  # rows a small window cut off the top of the bottom panel
        self._panel_press = 0                          # window row in the panel where the button went down (0: none)
        self._panel_from: tuple[int, int] | None = None      # row and column of the prompt where it went down
        self._panel_drag = False                       # ... and it has moved since
        self._picked: tuple[Any, float] = (None, 0.0)  # copied text stays marked for a moment: its span, until when
        self._clicks = (0.0, (-1, -1), 0)              # the last click on text that opens nothing: when, where, how many
        self._opened = False                           # a click has opened something: the help row is not needed any more
        self._notice, self._notice_until = "", 0.0
        self._on = False
        self._guest: int | None = None           # thread that shows its own full-screen view (transcript, sessions)
        self._last: list[str] = []
        self._last_cursor: Any = None
        self._dirty = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._patched: list[tuple[Any, str, Any]] = []
        self._signals: list[tuple[int, Any]] = []
        self._raw: Any = None
        self._saved_attrs: Any = None
        self._read_lock = threading.RLock()
        self._last_read = 0.0
        self._kept: deque[str] = deque()         # keys typed while nothing was reading
        self._readers = 0
        self._streams: tuple[Any, Any] = (None, None)
        self._continued = 0.0
        self.error = ""                          # the last drawing problem (tests and /doctor can read it)

    # ── lifecycle ──────────────────────────────────────────────────────
    def open(self) -> None:
        import termios
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        self._saved_attrs = termios.tcgetattr(sys.stdin.fileno())
        self._streams = (sys.__stdout__, sys.stderr)
        self._raw = plat.raw_terminal(isig=True)      # no echo between prompts; Ctrl+C stays a signal when nobody reads
        self._raw.__enter__()
        atexit.register(self.restore)
        self._swap_stdout(sys.__stdout__, _Stdout(sys.__stdout__, self))
        sys.stderr = _Stdout(self._streams[1], self)  # type: ignore[assignment]
        self._install_hooks()
        self._install_signals()
        self._enter()
        for name, fn in (("axon-screen", self._paint_loop), ("axon-screen-keys", self._pump_loop)):
            t = threading.Thread(target=fn, name=name, daemon=True)
            self._threads.append(t)
            t.start()

    def close(self, summary: bool = True) -> None:
        self._stop.set()
        self._dirty.set()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=1.0)
        text = self.transcript_text() if summary else ""
        self.restore()
        for obj, name, old in reversed(self._patched):
            setattr(obj, name, old)
        self._patched.clear()
        for num, prev in self._signals:
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(num, prev)
        self._signals.clear()
        if isinstance(sys.stderr, _Stdout):
            sys.stderr = self._streams[1]
        self._swap_stdout(None, sys.__stdout__)
        if self._raw is not None:
            with contextlib.suppress(Exception):
                self._raw.__exit__(None, None, None)
            self._raw = None
        atexit.unregister(self.restore)
        if text:
            with contextlib.suppress(Exception):
                sys.__stdout__.write(text)
                sys.__stdout__.flush()
        with contextlib.suppress(OSError):
            os.close(self.fd)

    def _swap_stdout(self, old: Any, new: Any) -> None:
        """Put *new* under whatever wraps stdout (the screen log, the spinner), so those keep working."""
        def matches(s: Any) -> bool:
            return s is old if old is not None else isinstance(s, _Stdout)
        if matches(sys.stdout):
            sys.stdout = new
            return
        s = sys.stdout
        while s is not None:
            inner = getattr(s, "__dict__", {}).get("_real")
            if inner is not None and matches(inner):
                s._real = new
                return
            s = inner

    def _enter(self) -> None:
        with self._tty:
            self._on = True
            self._last, self._last_cursor = [], None
            self._tty_write(ENTER + ("" if self.selecting else MOUSE_ON))
        self._dirty.set()

    def _leave(self) -> None:
        got = self._tty.acquire(timeout=0.5)      # also called from a signal handler: never wait forever
        try:
            if self._on:
                self._on = False
                self._tty_write(LEAVE)
        finally:
            if got:
                self._tty.release()

    def restore(self) -> None:
        """Terminal back to normal. Safe to call twice, from a signal handler and at interpreter exit."""
        self._leave()
        if self._saved_attrs is not None:
            with contextlib.suppress(Exception):
                import termios
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, self._saved_attrs)

    @contextlib.contextmanager
    def external(self) -> Iterator[None]:
        """Lend the whole terminal to another program (an editor)."""
        if not self._on:
            yield
            return
        self._leave()
        try:
            with plat.cooked_terminal():
                yield
        finally:
            if not self._stop.is_set():
                self._enter()

    def _tty_write(self, s: str) -> None:
        data = s.encode("utf-8", "replace")
        while data:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                time.sleep(0.005)
            except OSError:                      # the window is gone: nobody is left to draw for
                return

    # ── signals ────────────────────────────────────────────────────────
    def _install_signals(self) -> None:
        for name, handler in (("SIGTSTP", self._on_stop), ("SIGCONT", self._on_continue),
                              ("SIGTERM", self._on_end), ("SIGHUP", self._on_end)):
            num = getattr(signal, name, None)
            if num is None:
                continue
            try:
                prev = signal.getsignal(num)
                if name == "SIGHUP" and prev is signal.SIG_IGN:      # started under nohup
                    continue
                signal.signal(num, handler)
                self._signals.append((num, prev))
            except (ValueError, OSError):        # not the main thread: the exit hooks still restore the terminal
                return

    def _on_stop(self, _num: int, _frame: Any) -> None:
        """Ctrl+Z (or ``kill -TSTP``): a normal terminal for the shell, full screen again after ``fg``."""
        import termios
        fd, was_on, attrs = sys.stdin.fileno(), self._on, None
        if was_on:
            with contextlib.suppress(Exception):
                attrs = termios.tcgetattr(fd)
            self.restore()
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTSTP)
        # stopped here until the shell continues us
        signal.signal(signal.SIGTSTP, self._on_stop)
        if was_on:
            if attrs is not None:
                with contextlib.suppress(Exception):
                    termios.tcsetattr(fd, termios.TCSANOW, attrs)
            self._continued = time.monotonic()
            self._enter()

    def _on_continue(self, _num: int, _frame: Any) -> None:
        if self._on and time.monotonic() - self._continued > 1.0:    # stopped by SIGSTOP: the shell drew over the screen
            self._enter()

    def _on_end(self, num: int, frame: Any) -> None:
        """SIGTERM / SIGHUP: the terminal first, then the usual clean exit (the session is saved)."""
        self.restore()
        prev = next((p for n, p in self._signals if n == num), None)
        if callable(prev):
            prev(num, frame)
            return
        from axon.cli import _Terminated
        raise _Terminated(128 + num)

    # ── output ─────────────────────────────────────────────────────────
    def _current_tag(self) -> int | None:
        return None if threading.current_thread().name in _SIDE_THREADS else screen_log.current_tag

    @staticmethod
    def _is_spinner() -> bool:
        return threading.current_thread().name == "axon-spinner"

    def _control(self, seq: str) -> None:
        """Window title, bell, desktop notification: for the terminal itself."""
        with self._tty:
            self._tty_write(seq)

    def write(self, s: str) -> None:
        self._check_size()
        with self.lock:
            tokens = self.page.tokens(s)
            if self._guest is None and "\x1b[?1049h" not in s:
                for tok in tokens:
                    self.page.feed(tok)
                self._dirty.set()
                return
        self._write_guest(tokens)

    def _write_guest(self, tokens: list[str]) -> None:
        """A view of its own (transcript, session list) entered the alternate screen: it draws directly."""
        out: list[str] = []
        me = threading.get_ident()
        for tok in tokens:
            if tok == "\x1b[?1049h":
                with self._tty:
                    self._guest = me
                    out.append("\x1b[0m\x1b[2J\x1b[H")
            elif tok == "\x1b[?1049l" and self._guest == me:
                with self._tty:
                    self._tty_write("".join(out))
                    out = []
                    self._guest = None
                    self._last, self._last_cursor = [], None
            elif self._guest != me:
                with self.lock:
                    self.page.feed(tok)
            elif not re.match(r"\x1b\[\?(1000|1002|1006|2004)[hl]", tok):
                out.append(tok)
        if out:
            with self._tty:
                self._tty_write("".join(out))
        self._dirty.set()

    def _check_size(self) -> bool:
        cols, height = _size(self.fd)
        if (cols, height) == (self.cols, self.height):
            return False
        with self.lock:
            here = not self._placed
            top, follow, anchor, seen = (self.top, self.follow, self._anchor, self._seen) if here else self._places.get("", (0, True, None, (0, 0)))
            self.cols, self.height = cols, height
            new = self.page.resize(cols, height, anchor[0] if anchor and not follow else None)
            anchor = (new, 0) if new is not None else None
            if here:
                self._anchor = anchor
            else:
                self._places[""] = (top, follow, anchor, seen)
            self._press = self._drag = None
            self._epoch += 1
        with self._tty:
            self._last, self._last_cursor = [], None
        self._dirty.set()
        return True

    # ── the panel ──────────────────────────────────────────────────────
    def show_frame(self, owner: Any, rows: list[str], cursor: tuple[int, int] | None) -> None:
        with self.lock:
            self._resting = None
            before, self.panel = self.panel, Panel(owner, rows, cursor)
            if (before is None or before.owner is not owner) and not self._is_prompt(self.panel):
                self._place_view()
                self.follow = True       # a new question: what it is about is printed right above it
        self._dirty.set()

    def drop_frame(self, owner: Any) -> None:
        with self.lock:
            panel = self.panel
            if panel is None or panel.owner is not owner:
                return
            if self._is_prompt(panel):
                self._linger = (panel.rows, time.monotonic() + 0.3)
            else:
                self.follow = True       # answered: on to what happens next
            self.panel = None
            self._place_view()
        self._dirty.set()

    # ── main and the work beside it ────────────────────────────────────
    def view(self, ident: str) -> None:
        """Show that background work in the place of the conversation; "" goes back to the conversation, where it was left."""
        with self.lock:
            if ident != self.viewing:
                self.viewing = ident
                if ident and ident not in self._views:
                    self._views[ident] = TaskView(self.agent, ident, self.layout)
                self.task_view = self._views.get(ident)
                self._place_view()
        self._dirty.set()

    def _place_view(self) -> None:
        """Keep the scroll position of what was on screen and take up that of what is now. A question stands in the main
        conversation, so that is shown while one is open."""
        now = "" if self.focus() == "menu" else self.viewing
        if now == self._placed:
            return
        self._places[self._placed] = (self.top, self.follow, self._anchor, self._seen)
        self._placed = now
        self.top, self.follow, self._anchor, self._seen = self._places.pop(now, (0, True, None, (0, 0)))
        self.browsing, self.sel = False, None
        self._press = self._drag = None
        self._picked = (None, 0.0)

    def set_footer(self, rows: list[str] | None, cursor: tuple[int, int] | None = None) -> None:
        if rows is None and self.footer:
            self._linger = (self.footer[0], time.monotonic() + 0.3)
        self.footer = (rows, cursor) if rows is not None else None
        self._resting = None
        self._dirty.set()

    def _rest(self) -> None:
        """A command runs and nothing reads keys: the prompt stays at the bottom, with what is typed for later in it."""
        if self.panel is not None or self.footer is not None or not self._linger[0]:
            return
        ran = time.monotonic() - self._last_read             # since the prompt or a menu took its last key
        key = (len(self._kept), int(ran))
        if self._resting is not None and key == self._rest_key:
            return
        prompt = self._idle_prompt
        if self._resting is None:
            prompt._read_status()
        prompt.hint = f"Running{f' for {int(ran)}s' if ran >= 2 else ''} {T.glyph('dot')} what you type now is read when it is done"
        self._rest_key, self._resting = key, (prompt.build(self.cols), prompt.cursor)
        self._dirty.set()

    @staticmethod
    def _is_prompt(panel: Panel) -> bool:
        return bool(getattr(panel.owner, "is_prompt", False))

    def focus(self) -> str:
        """Who gets the keys: "menu" (a picker or an approval), "prompt", or "turn"."""
        if self.panel is not None:
            return "prompt" if self._is_prompt(self.panel) else "menu"
        return "turn"

    def _panel_rows(self) -> tuple[list[str], tuple[int, int] | None]:
        panel, footer = self.panel, self.footer
        cursor = None
        if panel is not None:
            rows, cursor = panel.rows, panel.cursor
        elif footer is not None:
            rows, cursor = footer
        elif time.monotonic() < self._linger[1]:
            rows = self._linger[0]
        elif self._resting is not None:
            rows, cursor = self._resting
        else:
            rows = []
        room = max(1, self.height - 2)
        self._cut = 0
        if len(rows) > room:                     # keep the end (keys, status) and the row with the cursor
            first = len(rows) - room
            if cursor is not None:
                first = min(first, max(0, cursor[0] - 1))
                cursor = (cursor[0] - first, cursor[1])
            rows, self._cut = rows[first:first + room], first
        return rows, cursor

    # ── blocks ─────────────────────────────────────────────────────────
    def entries(self) -> dict[int, Any]:
        """The blocks of what is on screen."""
        return self.task_view.entries() if self._placed and self.task_view is not None else self._page_entries()

    def _page_entries(self) -> dict[int, Any]:
        from axon.ui.render import get_transcript
        out = dict(self.extra)
        for e in get_transcript():
            out[e.uid] = e
        return out

    @staticmethod
    def openable(e: Any) -> bool:
        kind = getattr(e, "kind", "")
        return kind in ("tool", "thinking", "output") or kind == "prompt" and bool(e.keep)

    def _block_width(self) -> int:
        """As printed: never the last column, and within the max_width setting."""
        return max(20, min(self.cols - 1, T.layout_width(1)))

    def _open_rows(self, e: Any, opened: bool) -> list[str]:
        node = Node(e, 0, ())
        return self.layout.entry_rows(node, self._block_width(), expanded=opened, folded=False, selected=False,
                                      now=time.time())

    def _segment(self, e: Any, tag: int, lines: list[Line]) -> list[str] | None:
        """How a run of rows of one block is shown; None: as printed."""
        kind, running = e.kind, e.status == "running"
        flipped = tag in self.toggled
        if kind == "tool":
            work = self.layout.work_of(e)
            (self._behind.add if self.layout.goes_on(work, time.time()) else self._behind.discard)(tag)
            if not flipped and work is None and (running or all(ln.width == self.cols for ln in lines)):
                return None
            # opened, or printed for another window width: drawn again
            if plain(lines[0].text())[:1] != T.glyph("v"):
                return self.layout.call_rows(e, self._block_width(), time.time(), flipped,
                                             preview=sum(not ln.cont for ln in lines) > 1)
            return [f"{T.BORDER}{T.glyph('v')}{T.RST}{r[1:]}" if r[:1] == " " else r for r in self._open_rows(e, flipped)]
        if kind not in ("thinking", "output") or running:
            return None
        return folded(e, [ln.text() for ln in lines], flipped)

    def _build(self, first: int, last: int, rows: list[Row], seen: set[int], known: dict[int, Any]) -> None:
        lines = self.page.lines
        i = first
        while i < last:
            ln = lines[i]
            if ln.tag is None or ln.tag not in known or not self.openable(known[ln.tag]):
                text = ln.text()
                if text or not (rows and not rows[-1].text):       # never two empty rows in a row
                    rows.append(Row(text, ln.tag, ln))
                i += 1
                continue
            if known[ln.tag].kind == "tool" and _BATCH_HEAD.match(plain(ln.text())):
                rows.append(Row(ln.text(), None, ln))              # the header above the calls is nobody's block
                i += 1
                continue
            tag, j = ln.tag, i
            while j < last and lines[j].tag == tag:
                j += 1
            block = lines[i:j]
            shown = self._segment(known[tag], tag, block)
            if shown is None:
                rows += [Row(b.text(), tag, b) for b in block]
            elif tag not in seen or known[tag].kind != "tool":     # a card printed in two parts opens once
                rows += [Row(t, tag, ln) for t in shown]
            seen.add(tag)
            i = j

    def rows(self) -> list[Row]:
        """Every row of what is on screen, with an empty one between the text and the prompt."""
        with self.lock:
            if self._placed and self.task_view is not None:
                rows = self.task_view.rows(self._block_width(), self.toggled)
            else:
                rows = self._page_rows()
            return [*rows, Row("", None, rows[-1].line)] if rows and self.height >= 16 else rows

    def _page_rows(self) -> list[Row]:
        """Every row of the timeline as it is shown now. Rows far above the end do not change any more, so they are
        kept between frames."""
        with self.lock:
            page, known = self.page, self._page_entries()
            lines = page.lines
            beside = any(t in self._cold[3] for t in self._behind)            # work in the background, scrolled far up:
            key = (page.cleared, page.dropped, page.cols, self._epoch, beside and int(time.time() // 5))   # now and then
            ticking = any(t in self._cold[3] and (known[t].status == "running" or t in self._behind) for t in self.toggled if t in known)
            if self._cold[0] != key or ticking or self._cold[1] > len(lines):
                self._cold = (key, 0, [], set())
            _key, upto, cold, seen = self._cold
            edge = len(lines) - HOT_ROWS
            if edge - upto > 200 and not ticking:
                while edge > upto and lines[edge].tag is not None and lines[edge].tag == lines[edge - 1].tag:
                    edge -= 1
                self._build(upto, edge, cold, seen, known)
                self._cold = (key, edge, cold, seen)
                upto = edge
            out = list(cold)
            self._build(upto, len(lines), out, set(seen), known)
            while len(out) > 1 and not out[-1].text:
                out.pop()
            return out

    # ── view ───────────────────────────────────────────────────────────
    def _place(self, rows: list[Row], body_h: int) -> int:
        """First visible row. While the person reads further up, new output does not move the view."""
        most = max(0, len(rows) - body_h)
        if self.follow:
            self._anchor = None
            return most
        if self._anchor is not None:
            line, sub = self._anchor
            at = min(self.top, len(rows) - 1)
            if not (0 <= at < len(rows) and rows[at].line is line):
                hit = next((i for i, r in enumerate(rows) if r.line is line), None)
                if hit is not None:
                    run = hit
                    while run + 1 < len(rows) and rows[run + 1].line is line:
                        run += 1
                    self.top = min(hit + sub, run)
        return max(0, min(self.top, most))

    def _set_top(self, top: int, rows: list[Row], body_h: int) -> None:
        most = max(0, len(rows) - body_h)
        self.top = max(0, min(top, most))
        self.follow = self.top >= most
        self._anchor = None
        if not self.follow:
            line = rows[self.top].line
            sub = 0
            while self.top - sub - 1 >= 0 and rows[self.top - sub - 1].line is line:
                sub += 1
            self._anchor = (line, sub)

    def _measure(self) -> tuple[list[Row], int]:
        rows = self.rows()
        body_h = max(1, self.height - 1 - len(self._panel_rows()[0]))
        self.top = self._place(rows, body_h)
        return rows, body_h

    def _turn_wheel(self, delta: int) -> None:
        with self.lock:
            self._wheel = delta + (self._wheel if self._wheel * delta > 0 else 0)
        self._dirty.set()

    def _glide(self) -> bool:
        """Move the view on by a part of what the wheel asked for: one row at a time looks smooth, a fast turn goes faster."""
        with self.lock:
            left = self._wheel
            if left:
                step = -(-abs(left) // 4) * (1 if left > 0 else -1)
                self.scroll(step)
                self._wheel = left - step
                if self.follow or not self.top:           # at an end: the rest has nowhere to go
                    self._wheel = 0
            return bool(left)

    def scroll(self, delta: int) -> None:
        with self.lock:
            self._wheel = 0
            rows, body_h = self._measure()
            self._set_top(self.top + delta, rows, body_h)
        self._dirty.set()

    def to_end(self) -> None:
        self._wheel = 0
        self.follow = True
        self._dirty.set()

    def toggle(self, tag: int | None) -> bool:
        """Open or close a block; its first row stays where it is on the screen, or goes up as far as it takes to see
        what was opened at the lower edge."""
        with self.lock:
            entry = self.entries().get(tag) if tag is not None else None
            if entry is None or not self.openable(entry):
                return False
            rows, body_h = self._measure()
            at = next((i for i, r in enumerate(rows) if r.tag == tag), 0)
            y = at - self.top
            self.toggled.symmetric_difference_update({tag})
            self._epoch += 1
            rows = self.rows()
            mine = [i for i, r in enumerate(rows) if r.tag == tag] or [0]
            at, shown = mine[0], min(mine[-1] + 1 - mine[0], 6, body_h)
            self._set_top(max(at - y, at + shown - body_h) if y >= 0 else at, rows, body_h)
        self._dirty.set()
        return True

    def blocks(self, rows: list[Row] | None = None) -> list[int]:
        known, out = self.entries(), []
        for r in rows if rows is not None else self.rows():
            if r.tag is not None and (not out or out[-1] != r.tag) and r.tag not in out \
                    and r.tag in known and self.openable(known[r.tag]):
                out.append(r.tag)
        return out

    def _select(self, tag: int | None) -> None:
        with self.lock:
            self.sel = tag
            rows, body_h = self._measure()
            at = next((i for i, r in enumerate(rows) if r.tag == tag), None)
            if at is None:
                return
            if at < self.top or at >= self.top + body_h:
                self._set_top(at - body_h // 3, rows, body_h)
        self._dirty.set()

    # ── keys and mouse ─────────────────────────────────────────────────
    def notice(self, text: str, secs: float = 3.0) -> None:
        self._notice, self._notice_until = text, time.monotonic() + secs
        self._dirty.set()

    def set_selecting(self, on: bool) -> None:
        self.selecting = on
        with self._tty:
            self._tty_write(MOUSE_OFF if on else MOUSE_ON)
        self._dirty.set()

    def filter_key(self, key: str) -> str | None:
        """The key for whoever is reading, or None when the screen used it."""
        if key.startswith(plat.CPR_PREFIX):
            return None
        if self._guest is not None:
            if not key.startswith(plat.MOUSE_PREFIX) or plat.mouse_reporting():
                return key                       # the transcript viewer handles the mouse itself
            ev = plat.parse_mouse(key)
            return {"wheel-up": "up", "wheel-down": "down"}.get(ev.kind) if ev is not None else None
        if key.startswith(plat.MOUSE_PREFIX):
            ev = plat.parse_mouse(key)
            return self.on_mouse(ev) if ev is not None else None
        if key == "resize":
            self._check_size()
            return key
        if self.selecting:
            self.set_selecting(False)
            if key in ("f2", "esc"):
                return None
        if self.browsing:
            return self._browse_key(key)
        who = self.focus()
        if key == "f2":
            self.set_selecting(True)
            return None
        if key == "ctrl-o" and not getattr(self.panel and self.panel.owner, "is_monitor", False):
            self._browse(True)
            return None
        if who != "menu":
            page = max(1, self._body_h - 2)
            if key in ("pageup", "pagedown"):
                self.scroll(-page if key == "pageup" else page)
                return None
            if key in ("end", "ctrl-end") and not self.follow:
                self.to_end()
                return None
        if who == "turn" and key == "ctrl-z" and hasattr(signal, "SIGTSTP"):
            os.kill(os.getpid(), signal.SIGTSTP)
            return None
        if key == "enter":
            self.to_end()
        return key

    def _browse(self, on: bool) -> None:
        if on:
            with self.lock:
                rows, body_h = self._measure()
                shown = self.blocks(rows[self.top:self.top + body_h]) or self.blocks(rows)
            if not shown:
                self.notice("Nothing to open yet")
                return
            self.browsing = True
            self._select(shown[-1])
        else:
            self.browsing, self.sel = False, None
            self._dirty.set()

    def _browse_key(self, key: str) -> str | None:
        """Ctrl+O: walk the blocks with the arrow keys. Returns a key only when it ends this mode."""
        if key in ("esc", "q", "ctrl-o"):
            self._browse(False)
            return None
        if key == "ctrl-c":
            self._browse(False)
            return key
        with self.lock:
            blocks = self.blocks()
            at = blocks.index(self.sel) if self.sel in blocks else len(blocks) - 1
        if key in ("up", "k", "down", "j") and blocks:
            self._select(blocks[max(0, min(len(blocks) - 1, at + (1 if key in ("down", "j") else -1)))])
        elif key in ("enter", " ", "right", "left", "l", "h", "tab"):
            self.toggle(self.sel)
        elif key in ("pageup", "pagedown"):
            self.scroll((-1 if key == "pageup" else 1) * max(1, self._body_h - 2))
        elif key in ("home", "g") and blocks:
            self._select(blocks[0])
        elif key in ("end", "G") and blocks:
            self._select(blocks[-1])
            self.to_end()
        return None

    def on_mouse(self, ev: Any) -> str | None:
        """Scroll, select, open a block. A click in the panel of a menu or the prompt comes back as a key for its reader."""
        if ev.kind == "wheel-up":
            self._turn_wheel(-3)
            return None
        if ev.kind == "wheel-down":
            self._turn_wheel(3)
            return None
        if ev.button != 0 or ev.kind not in ("press", "drag", "release"):
            return None
        in_panel = self._body_h < ev.y < self.height
        row = ev.y - 1 - self._body_h + self._cut
        if ev.kind == "press":
            self._picked, self._panel_press = (None, 0.0), 0
            self._panel_from, self._panel_drag = None, False
            if in_panel and self.panel is not None:
                self._panel_press = ev.y
                self._panel_from = (row, ev.x - 1) if self._is_prompt(self.panel) else None
            elif in_panel and self.footer:
                owner = self.footer_owner                 # outside self.lock: the footer repaints under the output lock
                if owner is not None and owner.click(row, ev.x - 1):
                    self._panel_from = (row, ev.x - 1)
                    return None
        elif self._panel_from is not None and (self._panel_drag or ev.kind == "drag"):
            start, end, done = self._panel_from, (row, ev.x - 1), ev.kind == "release"
            if end == start and not self._panel_drag:
                return None
            self._panel_drag = not done
            if done:
                self._panel_from, self._panel_press = None, 0
            if self.panel is not None:
                return f"{plat.SELECT_PREFIX}{start[0]}:{start[1]}:{end[0]}:{end[1]}:{int(done)}" if self._is_prompt(self.panel) else None
            if self.footer and self.footer_owner is not None:
                self.footer_owner.drag(start, end, done)
            return None
        elif ev.kind == "release" and self._panel_press:
            same, self._panel_press = ev.y == self._panel_press, 0
            return f"{plat.CLICK_PREFIX}{row}:{ev.x - 1}" if same and self.panel is not None else None
        self._on_text(ev)
        return None

    def _on_text(self, ev: Any) -> None:
        """The mouse on the conversation: drag copies, a click opens a block or (twice, three times) takes a word, a row."""
        with self.lock:
            rows, body_h = self._rows, self._body_h
            spot = (self.top + ev.y - 1, ev.x - 1) if ev.y <= body_h else None
            if ev.kind == "press":
                self._press, self._drag = spot, None
                jump = self._jump
                if jump and ev.y - 1 == jump[0] and jump[1] <= ev.x - 1 < jump[2] or ev.y == self.height and not self.follow:
                    self._press = None                            # the button on the text, or the hint row
                    self.to_end()
                return
            if self._press is None:
                return
            if ev.kind == "drag":
                if ev.y <= 1:
                    self.scroll(-1)
                elif ev.y >= body_h:
                    self.scroll(1)
                spot = (self.top + min(ev.y, body_h) - 1, ev.x - 1)
                if spot != self._press or self._drag is not None:
                    self._drag = spot
                self._dirty.set()
                return
            text = self._dragged_text(rows) if self._drag is not None else ""
            pressed, dragged = self._press, self._drag is not None
            if dragged:
                self._picked = (self._span(), time.monotonic() + PICKED_S)
            self._press = self._drag = None
        self._dirty.set()
        if dragged:
            if text.strip():
                self.copy(text)
        elif spot is not None and spot[0] == pressed[0] and 0 <= pressed[0] < len(rows):
            self.sel = rows[pressed[0]].tag if self.browsing else None
            if self.toggle(rows[pressed[0]].tag):
                self._opened = True
            else:
                self._again(rows, spot)

    def _again(self, rows: list[Row], spot: tuple[int, int]) -> None:
        """A click on text that opens nothing. The second one in a row copies the word, the third the whole row."""
        when, where, count = self._clicks
        now = time.monotonic()
        count = count + 1 if now - when < 0.4 and where[0] == spot[0] and abs(where[1] - spot[1]) <= 1 else 1
        self._clicks = (now, spot, count)
        cells = [ch for ch, _st in parse_cells(rows[spot[0]].text)]
        row = "".join(ch or cells[n - 1] for n, ch in enumerate(cells))      # one character a column, a wide one twice
        if count < 2 or not row[spot[1]:spot[1] + 1].strip():
            return
        words = [m.span() for m in (re.finditer(r"\S.*\S|\S", row) if count > 2 else re.finditer(r"[\w./~@:+-]+|[^\w\s]", row))]
        lo, hi = next(((a, b) for a, b in words if a <= spot[1] < b), (0, 0))
        if hi:
            self._picked = (((spot[0], lo), (spot[0], hi - 1)), now + PICKED_S)
            self.copy("".join(cells[lo:hi]).rstrip(".:"))

    def _span(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        if self._press is None or self._drag is None:
            return self._picked[0] if time.monotonic() < self._picked[1] else None
        return (self._press, self._drag) if self._press <= self._drag else (self._drag, self._press)

    def _dragged_text(self, rows: list[Row]) -> str:
        span = self._span()
        if span is None:
            return ""
        (r1, c1), (r2, c2) = span
        out = []
        for r in range(max(0, r1), min(r2, len(rows) - 1) + 1):
            cells = parse_cells(rows[r].text)
            part = cells[c1 if r == r1 else 0:c2 + 1 if r == r2 else len(cells)]
            out.append("".join(ch for ch, _s in part).rstrip())
        return "\n".join(out)

    def copy(self, text: str) -> None:
        try:
            from axon.ui.clipboard import copy_to_clipboard
            ok = bool(copy_to_clipboard(text))
        except Exception:
            ok = False
        if not ok:                               # over ssh: ask the terminal itself (OSC 52)
            import base64
            self._control(f"\x1b]52;c;{base64.b64encode(text.encode('utf-8')).decode('ascii')}\x07")
        n = len(text)
        self.notice(f"Copied {n:,} character{'s' if n != 1 else ''}")

    # ── drawing ────────────────────────────────────────────────────────
    def _hint(self, hidden: int, new: bool) -> str:
        d = T.glyph("dot")
        if time.monotonic() < self._notice_until:
            return f"  {T.PRIMARY}{self._notice}{T.RST}"
        if self.selecting:
            return f"  {T.PRIMARY}Mouse off{T.RST} {T.MUTED}{d} drag to select, copy as usual {d} any key turns it back on{T.RST}"
        if self.browsing:
            return (f"  {T.PRIMARY}Blocks{T.RST} {T.MUTED}{d} up/down choose {d} enter open or close {d} pgup/pgdn scroll "
                    f"{d} esc back{T.RST}")
        if not self.follow:
            what = f"{hidden} row{'s' if hidden != 1 else ''} below{', new output' if new else ''}"
            key = "" if self.focus() == "menu" else f" {T.MUTED}{d} end jumps to the bottom{T.RST}"
            return f"  {T.PRIMARY}{what}{T.RST}{key}"
        if self._opened:
            return ""
        what = f"click opens a block {d} ctrl+o with the keys {d} wheel scrolls {d} drag copies {d} f2 mouse off"
        return f"  {T.SUBTLE}{T.whole_parts(what, self.cols - 3, d)}{T.RST}"

    def compose(self) -> tuple[list[str], tuple[int, int] | None]:
        """The whole window as rows, and where the cursor goes (0-based) or None."""
        with self.lock:
            w, h = self.cols, self.height
            panel, cursor = self._panel_rows()
            rows = self.rows()
            body_h = max(1, h - 1 - len(panel))
            if len(rows) < body_h and self.focus() == "menu" and getattr(self.agent, "busy", False):
                body_h = max(1, len(rows))       # a new chat: the choices stand right under the question, not at the far end
            self.top = self._place(rows, body_h)
            self._rows, self._body_h = rows, body_h
            printed = (self.task_view.grown if self._placed and self.task_view is not None else self.page.dropped + len(self.page.lines),
                       sum(e.kind == "text" for e in self.entries().values()))
            if self.follow:
                self._seen = printed
            span = self._span()
            out = []
            for k in range(self.top, min(len(rows), self.top + body_h)):
                text = rows[k].text
                if self.browsing and self.sel is not None and rows[k].tag == self.sel:
                    text = self._mark(text)
                if span is not None and span[0][0] <= k <= span[1][0]:
                    text = self._highlight(text, k, span)
                out.append(text)
            out += [""] * (body_h - len(out))
            self._jump = None
            if not self.follow and body_h > 2:
                out[-1] = self._jump_button(out[-1], body_h - 1, printed[1] - self._seen[1], printed[0] > self._seen[0])
            hint = self._hint(max(0, len(rows) - self.top - body_h), printed[0] > self._seen[0])
            offset = len(out)
            out += panel
            out.append(hint)
            out += [""] * (h - len(out))
            out = [T.truncate(r, w) if plat.str_width(r) > w else r for r in out[:h]]
            if cursor is None or self.browsing or offset + cursor[0] >= h:
                return out, None
            return out, (offset + cursor[0], min(cursor[1], w - 1))

    def _jump_button(self, text: str, row: int, answers: int, new: bool) -> str:
        """The lowest row of the text with the button on it that goes to the end, and says what came in meanwhile."""
        what = f"{answers} new message{'s' if answers != 1 else ''}" if answers > 0 else "New output" if new else "Jump to bottom"
        label = f" {what} (click) {T.glyph('down')} "
        at = (self.cols - plat.str_width(label)) // 2
        if at < 1:
            return text
        self._jump = (row, at, at + plat.str_width(label))
        cells = parse_cells(text)
        cells += parse_cells(" " * max(0, self._jump[2] - len(cells)))
        return render_cells(cells[:at] + parse_cells(f"{T.GRAY_PILL}{T.BOLD}{label}{T.RST}") + cells[self._jump[2]:])

    @staticmethod
    def _mark(text: str) -> str:
        cells = parse_cells(text)
        rest = cells[1:] if not cells or cells[0][0] in (" ", "│", "|") else cells     # never cover a character of the text
        return render_cells(parse_cells(f"{T.PRIMARY}{T.glyph('quote')}") + rest)

    def _highlight(self, text: str, row: int, span: tuple[tuple[int, int], tuple[int, int]]) -> str:
        (r1, c1), (r2, c2) = span
        cells = parse_cells(text)
        lo, hi = (c1 if row == r1 else 0), (c2 + 1 if row == r2 else len(cells))
        return render_cells([(ch, apply_sgr(st, "7")) if lo <= i < hi else (ch, st) for i, (ch, st) in enumerate(cells)])

    def paint(self) -> None:
        if not self._on or self._guest is not None:
            return
        size = (self.cols, self.height)
        rows, cursor = self.compose()            # needs the page: never while holding the terminal, a writer does the reverse
        with self._tty:
            if not self._on or self._guest is not None:
                return
            if size != (self.cols, self.height):     # resized in between: this frame is for the old window
                self._dirty.set()
                return
            buf: list[str] = []
            if len(self._last) != len(rows):
                self._last = ["\0"] * len(rows)
            for i, r in enumerate(rows):
                if r != self._last[i]:
                    # a full-width row leaves the cursor on its last column: erasing there would eat that character
                    tail = "" if plat.str_width(r) >= self.cols else "\x1b[K"
                    buf.append(f"\x1b[{i + 1};1H\x1b[0m{r}\x1b[0m{tail}")
            if not buf and cursor == self._last_cursor:
                return
            self._last, self._last_cursor = rows, cursor
            place = f"\x1b[{cursor[0] + 1};{cursor[1] + 1}H\x1b[?25h" if cursor is not None else "\x1b[?25l"
            text = ("\x1b[?25l" if buf else "") + "".join(buf) + place
            from axon.ui.render import sync_output_supported
            self._tty_write(f"\x1b[?2026h{text}\x1b[?2026l" if sync_output_supported() else text)

    def repaint(self) -> None:
        with self._tty:
            self._last, self._last_cursor = [], None
        self._dirty.set()

    def _paint_loop(self) -> None:
        while not self._stop.is_set():
            self._dirty.wait(0.2)                # clocks of running blocks, notices and the window size
            self._dirty.clear()
            if self._stop.is_set():
                return
            t0, gliding = time.monotonic(), False
            try:
                self._check_size()
                gliding = self._glide()
                self.paint()
                self.error = ""
            except Exception as e:  # noqa: BLE001 - one bad frame must not end the display; the next one repaints it all
                self.error = f"{type(e).__name__}: {e}"
                self._last, self._last_cursor = [], None
            self._stop.wait(max(0.0, (GLIDE_S if gliding else FRAME_S) - (time.monotonic() - t0)))

    def _pump_loop(self) -> None:
        """Keep the mouse working while nothing reads keys (a command runs, a turn is starting). Typed keys are kept
        in order for the next reader."""
        while not self._stop.wait(0.05):
            if self._readers or not self._on or time.monotonic() - self._last_read < 0.1:
                continue
            with contextlib.suppress(Exception):         # a prompt that cannot be drawn must not take the keys with it
                self._rest()
            if not self._read_lock.acquire(blocking=False):
                continue
            try:
                while self._on and not self._readers and (key := self._real_read(0.05, False)):
                    if kept := self.filter_key(key):
                        self._kept.append(kept)
            except EOFError:
                return
            except Exception:  # noqa: BLE001 - a key that fails here is dropped, the pump goes on
                continue
            finally:
                self._read_lock.release()

    # ── hooks into the shared input and frame code ─────────────────────
    def _patch(self, obj: Any, name: str, new: Any) -> Any:
        old = getattr(obj, name)
        self._patched.append((obj, name, old))
        setattr(obj, name, new)
        return old

    def _install_hooks(self) -> None:
        """Route the shared building blocks here while the screen is up; :meth:`close` puts them back."""
        import getpass

        from axon.session import interactive
        from axon.ui import picker, subagent_monitor
        screen = self

        self._real_read: Callable[..., str | None] = plat.read_key
        self._patch(plat, "read_key", self.read_key)
        flush = plat.flush_input
        self._patch(plat, "flush_input", lambda: (self._kept.clear(), flush())[1])

        def render(frame: Any, lines: list[str], cursor: tuple[int, int] | None = None) -> None:
            if frame.fullscreen:
                return old_render(frame, lines, cursor)
            cols = plat.term_size()[0]
            screen.show_frame(frame, [plat.truncate_ansi(ln, cols - 1) for ln in lines] or [""], cursor)

        def clear(frame: Any) -> None:
            if frame.fullscreen:
                return old_clear(frame)
            screen.drop_frame(frame)

        old_render = self._patch(picker.LiveFrame, "render", render)
        old_clear = self._patch(picker.LiveFrame, "clear", clear)
        calm = subagent_monitor.CalmFrame
        self._patch(calm, "render", lambda frame, lines, cursor=None: render(frame, lines, cursor))
        self._patch(calm, "clear", lambda frame: clear(frame))
        calm.is_monitor = True

        self._patch(builtins, "input", self.read_line)
        self._patch(getpass, "getpass", lambda prompt="Password: ", stream=None: self.read_line(prompt, secret=True))

        # A program started without its own stdin/stdout uses this terminal (an editor): it gets all of it.
        def lends(fn: Callable[..., Any]) -> Callable[..., Any]:
            def call(*args: Any, **kw: Any) -> Any:
                if any(kw.get(k) for k in ("stdin", "stdout", "stderr", "capture_output")) or kw.get("input") is not None:
                    return fn(*args, **kw)
                with screen.external():
                    return fn(*args, **kw)
            return call
        self._patch(subprocess, "call", lends(subprocess.call))
        self._patch(subprocess, "run", lends(subprocess.run))
        self._patch(interactive, "render_restored_conversation", self.show_history)

    def read_key(self, timeout: float | None = None, report_resize: bool = True) -> str | None:
        """``platform.read_key`` with the screen's own keys and the mouse taken out."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        self._readers += 1
        try:
            while True:
                if self._kept:
                    return self._kept.popleft()
                left = 0.1 if deadline is None else min(0.1, max(0.0, deadline - time.monotonic()))
                with self._read_lock:
                    if self._kept:               # the pump took a key while this waited for the lock: that one is older
                        return self._kept.popleft()
                    key = self._real_read(left, report_resize)
                    key = self.filter_key(key) if key else None
                if key:
                    return key
                if deadline is not None and time.monotonic() >= deadline:
                    return None
        finally:
            self._readers -= 1
            self._last_read = time.monotonic()

    def read_line(self, prompt: Any = "", secret: bool = False) -> str:
        """``input()`` in the panel: the question and the answer stay in the timeline."""
        from axon.ui.picker import LiveFrame
        head, _, label = str(prompt).rpartition("\n")
        if head:
            sys.stdout.write(head + "\n")
        frame, buf = LiveFrame(), ""
        with plat.raw_terminal(isig=False, bracketed_paste=True):
            try:
                while True:
                    shown = "*" * len(buf) if secret else buf
                    width = plat.str_width(label) + plat.str_width(shown)
                    frame.render([f"{label}{shown}"], (0, width))
                    key = plat.read_key()
                    if key == "ctrl-c":
                        raise KeyboardInterrupt
                    if key == "ctrl-d" and not buf:
                        raise EOFError
                    if key in ("enter", "ctrl-j"):
                        break
                    if key == "backspace":
                        buf = buf[:-1]
                    elif key == "ctrl-u":
                        buf = ""
                    elif key and key.startswith(plat.PASTE_PREFIX):
                        buf += T.sanitize(key[len(plat.PASTE_PREFIX):]).replace("\n", " ")
                    elif key and len(key) == 1 and key >= " ":
                        buf += key
            finally:
                frame.clear()
                sys.stdout.write(f"{label}{'*' * len(buf) if secret else buf}\n")
        return buf

    # ── restored conversations and the end of the session ──────────────
    def show_history(self, conversation: Any, session_id: str = "", ledger: Any = None, path: Any = None,
                     title: str = "") -> None:
        """Draw a restored conversation so that its blocks open like live ones."""
        from pathlib import Path

        from axon.ui.history_view import format_session_history
        from axon.ui.render import TRACE_LEVELS, format_conversation_replay
        from axon.ui.transcript_view import entries_from_messages
        messages = list(getattr(conversation, "messages", None) or [])
        if not messages:
            return
        restored = entries_from_messages(messages, registry=getattr(self.agent, "tools", None))
        for e in restored:
            self.extra[e.uid] = e
        by_id = {e.id: e.uid for e in restored if e.kind == "tool" and e.id}
        width, tags = max(30, self.cols - 4), []
        level = getattr(getattr(self.agent, "renderer", None), "trace_level", "normal")
        rows: list[str] = []
        if path:
            try:
                rows = format_session_history(Path(path), registry=self.layout.registry, width=width, tag="", row_tags=tags,
                                              tool_tags=by_id, trace_level=level)
            except Exception:  # noqa: BLE001 - an unreadable record: the messages below still show the conversation
                rows, tags = [], []
        if not rows:
            tags = []
            rows = format_conversation_replay(messages, width=width, tag="", row_tags=tags, detail=TRACE_LEVELS.index(level))
        for row, tag in zip(rows, tags or [None] * len(rows)):
            screen_log.set_tag(tag)
            sys.stdout.write(row + "\n")
        screen_log.set_tag(None)
        sys.stdout.write("\n")

    def transcript_text(self, limit: int = 3000) -> str:
        """The conversation for the normal scrollback, with the command that continues it."""
        rows = [r.text for r in self._page_rows()]
        cut = len(rows) - limit
        out = ([f"  {T.MUTED}{T.glyph('ellipsis')} {cut} earlier rows are in the session{T.RST}"] if cut > 0 else []) + rows[-limit:]
        session = getattr(self.agent, "session", None)
        sid = str(getattr(session, "active_session_id", "") or "")
        if sid and getattr(getattr(self.agent, "conversation", None), "messages", None):
            out += ["", f"  {T.MUTED}Continue this conversation:{T.RST} axon --resume {sid}"]
        return "\n".join(out) + "\n"


__all__ = ["Screen", "ScreenFooter", "active", "footer_class", "output_block", "start", "stop", "unsupported", "wanted"]
