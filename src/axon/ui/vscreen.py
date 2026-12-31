"""
The page behind the full-screen mode: an endless terminal page kept in memory.

Axon's renderer, spinner, menus and commands all talk to a normal scrolling terminal: they print
rows, and redraw the last few with "cursor up" and "erase". :class:`Page` understands exactly that
vocabulary and keeps every row, so the full-screen mode (:mod:`axon.ui.fullscreen`) can show any
part of it, scroll through it and swap a block for its opened form. Rows remember which transcript
entry they belong to (``tag``), as the screen log's row model does.

Nothing here writes to a terminal.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from axon import platform as plat

# OSC, CSI, other escapes, single control characters, or a run of printable text.
TOKEN_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;:?<>=]*[ -/]*[@-~]|\x1b[()][A-Za-z0-9]|\x1b[^\[\]()]"
                      r"|[\x00-\x1a\x1c-\x1f\x7f]|[^\x00-\x1f\x7f]+")
_FOR_TERMINAL = re.compile(r"\x1b\](?:0|2|9|777;notify);")       # window title and desktop notifications
_ROW_TAG = re.compile(r"\x1b\]axon-row;(\d+)\x07")                 # written by the spinner, see render._row_tag
_PARTIAL_RE = re.compile(r"\x1b(?:\[[0-9;:?<>=]*[ -/]*|\][^\x07\x1b]{0,4096}\x1b?|[()]?)$")

MAX_ROWS = 20_000        # rows kept; the oldest go first (the session file still has everything)
HOT_ROWS = 400           # newest rows kept as cells; older ones are stored as finished text
_LEAD = frozenset(" │|▎▏┊")
_RULES = frozenset("─━═╌┄-│┤├╮╯╰╭╴╶ ")

Cell = tuple[str, str]   # (character, style); the right half of a wide character is ("", style)
_BLANK: Cell = (" ", "")


# ─── styles ─────────────────────────────────────────────────────────────────

_SGR_CACHE: dict[tuple[str, str], str] = {}


def _attrs(style: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in style.split("|") if style else ():
        key, _, val = part.partition("=")
        out[key] = val
    return out


def apply_sgr(style: str, params: str) -> str:
    """The style after ``ESC [ params m``. A style is a canonical string, so equal looks compare equal."""
    hit = _SGR_CACHE.get((style, params))
    if hit is not None:
        return hit
    a = _attrs(style)
    nums = [p.split(":")[0] for p in params.split(";")] if params else ["0"]
    i = 0
    while i < len(nums):
        n = int(nums[i] or 0) if (nums[i] or "0").isdigit() else -1
        if n == 0:
            a = {k: v for k, v in a.items() if k == "link"}
        elif n in (1, 2, 3, 4, 5, 7, 8, 9):
            a[f"a{n}"] = str(n)
        elif n in (21, 22):
            a.pop("a1", None)
            a.pop("a2", None)
        elif n in (23, 24, 25, 27, 28, 29):
            a.pop(f"a{n - 20}", None)
        elif n in (38, 48):
            size = 3 if nums[i + 1:i + 2] == ["5"] else 5
            a["fg" if n == 38 else "bg"] = ";".join(nums[i:i + size])
            i += size - 1
        elif 30 <= n <= 37 or 90 <= n <= 97:
            a["fg"] = str(n)
        elif 40 <= n <= 47 or 100 <= n <= 107:
            a["bg"] = str(n)
        elif n == 39:
            a.pop("fg", None)
        elif n == 49:
            a.pop("bg", None)
        i += 1
    out = "|".join(f"{k}={a[k]}" for k in sorted(a))
    if len(_SGR_CACHE) > 8000:
        _SGR_CACHE.clear()
    _SGR_CACHE[(style, params)] = out
    return out


def _set_link(style: str, url: str) -> str:
    a = _attrs(style)
    a.pop("link", None)
    if url:
        a["link"] = url.replace("|", "%7C")
    return "|".join(f"{k}={a[k]}" for k in sorted(a))


def render_cells(cells: list[Cell]) -> str:
    """Cells as one self-contained row of text with escapes (trailing plain blanks dropped)."""
    end = len(cells)
    while end and cells[end - 1] == _BLANK:
        end -= 1
    out: list[str] = []
    now, link = "", ""
    for ch, style in cells[:end]:
        if style != now:
            a = _attrs(style)
            new_link = a.pop("link", "")
            if link and new_link != link:
                out.append("\x1b]8;;\x1b\\")
            out.append("\x1b[0m" + (f"\x1b[{';'.join(a.values())}m" if a else ""))
            if new_link and new_link != link:
                out.append(f"\x1b]8;;{new_link}\x1b\\")
            now, link = style, new_link
        out.append(ch)
    if link:
        out.append("\x1b]8;;\x1b\\")
    if now:
        out.append("\x1b[0m")
    return "".join(out)


def _char_cells(text: str, style: str) -> list[Cell]:
    if text.isascii():
        return [(c, style) for c in text]
    cells: list[Cell] = []
    for c in text:
        w = plat.char_width(c)
        if w == 0:
            if cells:                    # a combining mark or variation selector belongs to the character before it
                k = len(cells) - 1
                while k and not cells[k][0]:
                    k -= 1
                cells[k] = (cells[k][0] + c, cells[k][1])
            continue
        cells.append((c, style))
        if w == 2:
            cells.append(("", style))
    return cells


def parse_cells(text: str) -> list[Cell]:
    """The inverse of :func:`render_cells` (also for any row of styled text without cursor movement)."""
    cells: list[Cell] = []
    style = ""
    for tok in TOKEN_RE.findall(text):
        if tok.startswith("\x1b[") and tok.endswith("m"):
            style = apply_sgr(style, tok[2:-1])
        elif tok.startswith("\x1b]8;"):
            style = _set_link(style, _osc_link(tok))
        elif tok[0] >= " " and tok[0] != "\x7f":
            cells += _char_cells(tok, style)
    return cells


def _osc_link(tok: str) -> str:
    body = tok[4:-1] if tok.endswith("\x07") else tok[4:-2]
    return body.partition(";")[2]


# ─── rows ───────────────────────────────────────────────────────────────────

class Line:
    """One row. ``cont``: the row above ran over the right edge into this one; ``lead`` is then the rail or
    indentation repeated in front of it when the window got narrower (it is not part of the text). ``more``: what a
    narrower window cut off (the end of a frame or band), for when it gets wider again."""
    __slots__ = ("cells", "_text", "tag", "cont", "width", "live", "lead", "more")

    def __init__(self, width: int, cont: bool = False, tag: int | None = None) -> None:
        self.cells: list[Cell] | None = []
        self._text: str | None = None
        self.tag = tag
        self.cont = cont
        self.width = width            # columns of the window it was printed for
        self.lead: list[Cell] = []
        self.more: list[Cell] = []
        self.live = False             # a spinner row: redrawn all the time, never part of a block

    def text(self) -> str:
        if self._text is None:
            self._text = render_cells(self.lead + (self.cells or []))
        return self._text

    def edit(self) -> list[Cell]:
        if self.cells is None:
            self.cells = parse_cells(self._text or "")[len(self.lead):]
        self._text = None
        return self.cells

    def freeze(self) -> None:
        self.text()
        self.cells = None

    @property
    def blank(self) -> bool:
        return not (self.text() if self.cells is None or self._text is not None else any(c != _BLANK for c in self.cells))


class Page:
    """The rows and the cursor. ``tag_of`` names the transcript entry being printed (None: nothing foldable) and
    ``is_live`` says whether the text being written is a spinner row."""

    def __init__(self, cols: int, height: int, tag_of: Callable[[], int | None] = lambda: None,
                 is_live: Callable[[], bool] = lambda: False, control: Callable[[str], None] | None = None) -> None:
        self.cols, self.height = max(1, cols), max(1, height)
        self.lines: list[Line] = [Line(self.cols)]
        self.row = self.col = 0
        self.style = ""
        self.version = 0
        self.dropped = 0            # rows that fell off the top so far
        self.cleared = 0            # how often the page was wiped
        self._tag_of, self._is_live = tag_of, is_live
        self._control = control     # gets what is meant for the terminal itself (title, bell, notifications)
        self._saved = (0, 0)
        self._live_tag: int | None = None     # the entry the live row being written belongs to (render._row_tag)
        self._pending = ""
        self._frozen = 0

    # ── writing ────────────────────────────────────────────────────────
    def tokens(self, s: str) -> list[str]:
        """Complete tokens of *s*; a sequence cut in half waits for the next write."""
        s, self._pending = self._pending + s, ""
        esc = s.rfind("\x1b", max(0, len(s) - 4200))
        if esc != -1 and _PARTIAL_RE.fullmatch(s[esc:]):
            s, self._pending = s[:esc], s[esc:]
        return TOKEN_RE.findall(s)

    def write(self, s: str) -> None:
        for tok in self.tokens(s):
            self.feed(tok)

    def feed(self, tok: str) -> None:
        self.version += 1
        c = tok[0]
        if c == "\x1b":
            self._escape(tok)
        elif c == "\n":
            self.row += 1
            self.col = 0
            self._live_tag = None
            self._ensure_row()
        elif c == "\r":
            self.col = 0
        elif c == "\b":
            self.col = max(0, self.col - 1)
        elif c == "\t":
            self._put(" " * (8 - self.col % 8))
        elif c == "\x07":
            self._forward(tok)
        elif c >= " " and c != "\x7f":
            self._put(tok)

    def _forward(self, tok: str) -> None:
        if self._control is not None:
            self._control(tok)

    def remove(self, lines: list[Line]) -> None:
        """Take rows out again (a question that has been answered)."""
        gone = {id(ln) for ln in lines}
        self.row -= sum(id(ln) in gone for ln in self.lines[:self.row])
        self._frozen -= sum(id(ln) in gone for ln in self.lines[:self._frozen])
        self.lines = [ln for ln in self.lines if id(ln) not in gone]
        self.version += 1
        self._ensure_row()

    def _ensure_row(self) -> None:
        while self.row >= len(self.lines):
            self.lines.append(Line(self.cols))
        cold = len(self.lines) - HOT_ROWS
        while self._frozen < cold:
            self.lines[self._frozen].freeze()
            self._frozen += 1
        if len(self.lines) > MAX_ROWS + 500:
            cut = len(self.lines) - MAX_ROWS
            del self.lines[:cut]
            self.row = max(0, self.row - cut)
            self._frozen = max(0, self._frozen - cut)
            self.dropped += cut

    def _put(self, text: str) -> None:
        cells = _char_cells(text, self.style)
        if not cells:
            return
        live = self._is_live()
        tag = self._live_tag if live else self._tag_of()
        i = 0
        while i < len(cells):
            if self.col >= self.cols:          # past the right edge: the row continues below
                self.row += 1
                self.col = 0
                self._ensure_row()
                self.lines[self.row].cont = True
            room = self.cols - self.col
            part = cells[i:i + room]
            if len(part) == room and i + room < len(cells) and cells[i + room][0] == "" and room > 1:
                part = part[:-1]               # a wide character does not fit in the last column
            line = self.lines[self.row]
            had = line.blank
            row = line.edit()
            if had or line.tag is None:
                line.tag = tag
            line.live = live
            line.width = self.cols
            if len(row) < self.col:
                row.extend([_BLANK] * (self.col - len(row)))
            row[self.col:self.col + len(part)] = part
            i += len(part)
            self.col += len(part)
            if i < len(cells):
                self.col = self.cols

    def _reset_row(self, line: Line) -> None:
        line.cells, line._text, line.tag, line.live, line.cont, line.lead = [], None, None, False, False, []

    def _escape(self, tok: str) -> None:
        if tok.startswith("\x1b]"):
            if tok.startswith("\x1b]8;"):
                self.style = _set_link(self.style, _osc_link(tok))
            elif (m := _ROW_TAG.match(tok)):
                self._live_tag = int(m.group(1))
            elif _FOR_TERMINAL.match(tok):       # the rest (clipboard, colours, files) is never sent on: it may be a program's output
                self._forward(tok)
            return
        if tok in ("\x1b7", "\x1b8"):
            if tok == "\x1b7":
                self._saved = (self.row, self.col)
            else:
                self.row, self.col = min(self._saved[0], len(self.lines) - 1), self._saved[1]
            return
        if not tok.startswith("\x1b["):
            return
        body, final = tok[2:-1], tok[-1]
        if final == "m":
            self.style = apply_sgr(self.style, body)
            return
        if body[:1] in ("?", "<", ">", "="):
            return                                # terminal modes: the screen owner decides those
        nums = [int(p) if p.isdigit() else 0 for p in body.split(";")] if body else []
        n = max(1, nums[0]) if nums else 1
        if final == "A":
            self.row = max(0, self.row - n)
        elif final == "B":
            self.row += n
            self._ensure_row()
        elif final == "C":
            self.col = min(self.cols - 1, self.col + n)
        elif final == "D":
            self.col = max(0, self.col - n)
        elif final == "G":
            self.col = min(self.cols, n) - 1
        elif final in "Hf":
            top = max(0, len(self.lines) - self.height)
            self.row = top + n - 1
            self.col = min(self.cols, max(1, nums[1]) if len(nums) > 1 else 1) - 1
            self._ensure_row()
        elif final == "K":
            line = self.lines[self.row]
            mode = nums[0] if nums else 0
            if mode == 2 or (mode == 0 and self.col == 0):
                self._reset_row(line)
            elif mode == 0:
                del line.edit()[self.col:]
            else:
                row = line.edit()
                row[:self.col + 1] = [_BLANK] * min(len(row), self.col + 1)
        elif final == "J":
            mode = nums[0] if nums else 0
            if mode in (2, 3):
                self.clear()
            elif mode == 0:
                del self.lines[self.row + 1:]
                self._frozen = min(self._frozen, len(self.lines))
                if self.col == 0:
                    self._reset_row(self.lines[self.row])
                else:
                    del self.lines[self.row].edit()[self.col:]

    def clear(self) -> None:
        self.lines = [Line(self.cols)]
        self.row = self.col = self._frozen = 0
        self.cleared += 1
        self.version += 1

    # ── window size ────────────────────────────────────────────────────
    def resize(self, cols: int, height: int, follow: Line | None = None) -> Line | None:
        """Fit every row to a new window width (joined again when it gets wider). ``follow`` is a row whose new
        place is returned, so the view can stay on what the person was reading."""
        self.height = max(1, height)
        cols = max(1, cols)
        if cols == self.cols:
            return follow
        self.cols = cols
        self.version += 1
        out: list[Line] = []
        found: Line | None = None
        cursor: Line | None = None
        i, n = 0, len(self.lines)
        while i < n:
            group = [self.lines[i]]
            i += 1
            while i < n and self.lines[i].cont:
                group.append(self.lines[i])
                i += 1
            first = group[0]
            if len(group) == 1 and not first.more and self._fits(first, cols):
                new = [first]
            else:
                cells: list[Cell] = []
                for g in group:
                    cells += (g.cells if g.cells is not None else parse_cells(g.text())[len(g.lead):]) + g.more
                new = []
                lead = [] if first.live else leading(cells, cols // 3)
                parts = split_cells(cells, cols, hard=first.live, lead=len(lead))
                for k, part in enumerate(parts):
                    ln = Line(first.width, cont=k > 0, tag=first.tag)
                    ln.cells, ln.live, ln.lead = part, first.live, lead if k else []
                    ln.more = cells[len(part):] if len(parts) == 1 else []
                    new.append(ln)
            if follow is not None and found is None and any(g is follow for g in group):
                found = new[0]
            if any(g is self.lines[self.row] for g in group):
                cursor = new[-1]
            out += new
        self.lines = out
        self._frozen = 0
        if cursor is not None:
            self.row = next(k for k in range(len(out) - 1, -1, -1) if out[k] is cursor)
        self.row = min(self.row, len(out) - 1)
        self.col = min(self.col, cols - 1)
        self._ensure_row()
        return found

    @staticmethod
    def _fits(line: Line, cols: int) -> bool:
        if line.cells is not None:
            return len(line.cells) <= cols
        return plat.str_width(line.text()) <= cols


def leading(cells: list[Cell], most: int) -> list[Cell]:
    """The rail and indentation in front of a row's text (nothing when it is wider than *most*)."""
    n = next((i for i, (ch, _s) in enumerate(cells) if ch not in _LEAD), len(cells))
    return cells[:n] if n <= most else []


def split_cells(cells: list[Cell], cols: int, hard: bool = False, lead: int = 0) -> list[list[Cell]]:
    """Rows of at most *cols* cells, broken after a space when there is one. A rule or frame edge that sticks out is
    cut instead of wrapped: half a line of dashes on a row of its own says nothing."""
    if len(cells) <= cols:
        return [cells]
    if not hard and all(ch in _RULES for ch, _s in cells[cols - 8:]):
        return [cells[:cols]]
    rows: list[list[Cell]] = []
    rest = cells
    while len(rest) > cols:
        cut = cols
        if not hard:
            space = next((k for k in range(cols - 1, cols // 2, -1) if rest[k][0] == " "), None)
            cut = space + 1 if space is not None else cols
        if cut < len(rest) and rest[cut][0] == "" and cut > 1:
            cut -= 1
        rows.append(rest[:cut])
        rest = rest[cut:]
        if len(rows) == 1:
            cols -= lead                 # the rows below start with the same rail
    if rest or not rows:
        rows.append(rest)
    return rows


def plain(row: Any) -> str:
    return plat.strip_ansi(str(row))


__all__ = ["Line", "Page", "TOKEN_RE", "apply_sgr", "parse_cells", "plain", "render_cells", "split_cells"]
