"""
Tool calls in the terminal: one block per call, the same while it runs and after it ended (``call_rows``)::

    ● Bash  Show the files and recent history  1.2s
      ⎿  $ ls -la && git log --oneline | head -5
         total 8
         drwxr-xr-x  4 me  staff  128 Dec 30 21:00 .
         … +6 more lines · /output 1
         6de374c release: 0.35.2
    ● Read  app.py  10 lines
    ● Bash  Run the tests  failed · exit 1 · 3.4s
      ⎿  $ pytest -q
         E   assert 1 == 2

The dot says how the call stands: green ended well, red failed (the row says so in words too), blinking
is running, an empty circle waits for its turn. While a command runs the block shows the last rows it
printed. ``full=True`` is the opened block: the whole command, every argument and the complete output.

Why the model made the call, who allowed it and where the result went are in ``/transcript``,
``/output K`` and at the detailed trace level.

Everything here is pure: data in, styled rows out (each at most *width* columns). The live renderer,
the restored-session views and the transcript viewer all call it, so they agree.
"""
from __future__ import annotations

import os
import re
import signal
import time
from dataclasses import dataclass, field, replace
from itertools import groupby
from typing import Any

from axon.agent import decision as _decision

from axon.ui.theme import (
    BOLD, DIM, ERROR, INFO, ITALIC, MUTED, PRIMARY, RST, SUBTLE, SUCCESS, SYNAPSE, TEXT, WARNING,
    display_width, glyph, hard_wrap_ansi, sanitize, shorten_path, strip_ansi, truncate, wrap_ansi,
)

GUTTER = 5               # columns in front of a block's body rows ('  ⎿  ')
OUTPUT_ROWS = 3          # rows of result preview, the '+N more' pointer included
SHELL_ROWS = 4           # ... of a shell command's output: its start, the pointer and its last row
LIVE_ROWS = 4            # the last rows a running command printed
COMMAND_ROWS = 4         # rows of a shell command before '+N more lines' (the opened block has them all)
ANSWER_ROWS = 4          # of a question with its answer
SHOW_OPTIONS_FROM = 80   # narrower windows drop the extra options of the header row first ...
SHOW_PREVIEW_FROM = 46   # ... then the result preview shrinks to one row
CHANGED_FILE_ROWS = 4    # files a shell command changed that are listed under its output
DIFF_BODY_ROWS = 8       # changed lines of an Edit / Write before '+N more lines'
LIVE_BLOCK_ROWS = 200    # newest rows an opened block shows while its command still runs
SHOW_SECS_FROM = 1.0     # a shorter call does not say how long it took
BLINK_S = 0.6
STOPPED = "stopped before it finished"
AT_LIMIT = "stopped at its step limit"

# Arguments that carry no choice of the model (defaults, limits, plumbing): not worth a place on the input line.
_NOISY_OPTIONS = {
    "output_mode", "head_limit", "-A", "-B", "-C", "-n", "multiline", "timeout", "timeout_s", "run_in_background",
    "description", "offset", "limit", "num_results", "max_results", "per_page", "page", "format", "encoding",
    "context", "case_insensitive", "max_depth", "depth", "recursive", "show_hidden",
}
_EMPTY_NOTES = {"no matches", "no files matched", "(empty directory)", "(no output)"}
_DIFF_TOOLS = {"Write", "WriteFile", "write_to_file", "Edit", "EditFile", "replace_file_content",
               "MultiEdit", "Patch", "NotebookEdit"}
_BASH_TOOLS = {"Bash", "bash", "run_command"}
_LS_TOOLS = {"Ls", "list_dir"}
_GREP_TOOLS = {"Grep", "grep_search"}
_READ_TOOLS = {"Read", "ReadFile", "view_file", "read_file"}
_SUBAGENT_TOOLS = {"Task", "Agent"}
_LIST_TOOLS = {"TodoWrite", "TaskCreate", "TaskUpdate", "TaskGet", "TaskList"}        # the task list, not subagents
_NAMES = {**dict.fromkeys(_SUBAGENT_TOOLS, "Agent"), **dict.fromkeys(_LIST_TOOLS, "Tasks"), "AskUserQuestion": "Question",
          "ExitPlanMode": "Plan"}        # tools whose name says nothing to a person

_NUMBERED_RE = re.compile(r"^\s*(\d+)→(.*)$")
_GREP_HIT_RE = re.compile(r"^(.+?):(\d+)[:-](.*)$")
_SIZE_SUFFIX_RE = re.compile(r" \([\d.]+ ?[KMGB]+\)$")
_TREE_PREFIX_RE = re.compile(r"^[\s│├└─|`\\-]*(?=\S)")
_ERROR_WORDS = re.compile(r"error|fatal|failed|not found|no such|denied|exception|cannot|can't|invalid|^E {2,}", re.I)       # 'E   assert …': pytest


@dataclass
class CardCall:
    """Everything one block shows. *state*: 'queued', 'running', 'done' or 'stopped'."""
    name: str
    inp: dict[str, Any] = field(default_factory=dict)
    allowed: str = ""             # permission text ('allowed: bypass mode is on') or its short form
    content: str = ""             # the result text the model received; while it runs, what it printed so far
    is_error: bool = False
    duration: float | None = None
    state: str = "done"
    hint: str = "/output"         # where the full result is: '/output 7', '/transcript', '' when a click opens it
    notes: list[str] = field(default_factory=list)   # hook messages and the like (rare)
    registry: Any = None
    workspace: str = ""           # paths under it are shown relative (default: the current folder)
    agent: Any = None             # the subagent this call started (SubagentTask): the block shows its steps
    work: Any = None              # what it left running in the background: the block shows how that stands now
    background: str = ""          # the words for that in the header row ('in the background', 'finished')


# ─── small helpers ─────────────────────────────────────────────────────────

def _render() -> Any:
    from axon.ui import render
    return render


def _elapsed(seconds: float) -> str:
    """'3.3s', '1m 04s': the clock of a call that is still running (the same one the transcript viewer shows)."""
    from axon.ui.transcript_view import fmt_secs as viewer_secs
    return viewer_secs(seconds)


def tidy_paths(text: str, workspace: str = "") -> str:
    """*text* with the workspace folder cut off the front of paths and the home folder written as ~."""
    # A path may be written with either separator (models often write C:/proj/src on Windows), so try both spellings.
    def cut(text: str, folder: str, replacement: str) -> str:
        for spelled in dict.fromkeys((folder, folder.replace("\\", "/"), folder.replace("/", "\\"))):
            for sep in ("/", "\\"):
                text = text.replace(spelled + sep, replacement + sep if replacement == "~" else "")
            text = text.replace(spelled, replacement)
        return text

    root = (workspace or os.getcwd()).rstrip("/\\")
    if root and len(root) > 1:
        text = cut(text, root, ".")
    home = os.path.expanduser("~").rstrip("/\\")
    if home and len(home) > 1:
        text = cut(text, home, "~")
    return text


def _wrap_plain(text: str, width: int, max_rows: int) -> list[str]:
    """*text* wrapped at spaces (never inside a word) to at most *max_rows* rows; a word wider than the row,
    such as a long path, keeps its tail behind a leading ellipsis. The last row ends with an ellipsis when cut."""
    width = max(8, width)
    ellipsis = glyph("ellipsis")
    rows: list[str] = []
    current = ""
    for word in text.split(" "):
        if display_width(word) > width:
            word = ellipsis + word[-(width - 1):]
        if current and display_width(current) + 1 + display_width(word) > width:
            rows.append(current)
            current = word
        else:
            current = f"{current} {word}" if current else word
    if current:
        rows.append(current)
    if len(rows) > max_rows:
        rows = rows[:max_rows]
        rows[-1] = truncate(rows[-1], width - 1, "") + ellipsis
    return rows


def _wrap(styled: str, width: int, max_rows: int) -> list[str]:
    """*styled* wrapped to *width* columns, at most *max_rows* rows (the last one ends with an ellipsis)."""
    rows = wrap_ansi(styled, max(8, width)) if styled else []
    if len(rows) <= max_rows:
        return rows
    rows = rows[:max_rows]
    rows[-1] = truncate(rows[-1], max(1, width - 1), "") + f"{SUBTLE}{glyph('ellipsis')}{RST}"
    return rows


def _fit(styled: str, width: int) -> str:
    return truncate(styled, max(8, width))


def _pointer(more: int, hint: str, unit: str = "") -> str:
    where = f" {glyph('dot')} {hint}" if hint else ""
    return f"{SUBTLE}{glyph('ellipsis')} +{more} more{unit.removesuffix('s') if more == 1 else unit}{where}{RST}"


def _pointer_width(more: int, hint: str, unit: str = "") -> int:
    return display_width(_pointer(more, hint, unit))


def _preview(rows: list[str], hint: str, width: int, unit: str = " lines", limit: int = OUTPUT_ROWS,
             last: int = 0) -> list[str]:
    """At most *limit* rows: all of *rows* when they fit, else the first ones, the pointer and the *last* ones.
    Blank rows are left out (and counted as part of the rest)."""
    shown = [r for r in rows if strip_ansi(r).strip()]
    if len(shown) > limit:
        keep = limit - 1 - last
        shown = shown[:keep] + [_pointer(len(rows) - keep - last, hint, unit)] + (shown[-last:] if last else [])
    return [_fit(r, width) for r in shown]


def _text_lines(content: str) -> list[str]:
    lines = [l.rstrip().expandtabs(4) for l in sanitize(content or "").splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


# ─── the call ──────────────────────────────────────────────────────────────

def _option_text(key: str, value: Any) -> str:
    key = sanitize(strip_ansi(key))           # model-written arguments: no raw escapes
    if value is True:
        return key
    return f"{key}={' '.join(sanitize(strip_ansi(str(value))).split())[:24]}"


def input_options(name: str, inp: dict[str, Any]) -> list[str]:
    """Up to two options the model chose beyond the main argument ('glob=*.py', '-i'); defaults and plumbing
    ('output_mode', 'head_limit', '-A', timeouts ...) are left out."""
    render = _render()
    covered = set(render._TARGET_KEYS[name]) if name in render._TARGET_KEYS else {render._generic_target_key(inp)}
    covered |= set(render._BODY_KEYS)
    out = []
    for key, value in inp.items():
        key = str(key)
        if key.startswith("_") or key in covered or key in _NOISY_OPTIONS or value in (None, "", [], {}, False, 0):
            continue
        if isinstance(value, (dict, list)):
            continue
        out.append(_option_text(key, value))
    return out[:2]


def _command_lines(c: CardCall) -> list[str]:
    """The lines of a shell command as the model wrote them, workspace paths shortened."""
    inp = c.inp if isinstance(c.inp, dict) else {}
    return [tidy_paths(line, c.workspace) for line in _render()._command_lines(inp)]


def _command_rows(c: CardCall, width: int, limit: int) -> list[str]:
    """'$ npm test' and the rest of the command under it, at most *limit* rows (0: all of them)."""
    rows = [f"{TEXT}{r}{RST}" for line in _command_lines(c) for r in _wrap_plain(line, width - 2, 10_000) or [""]]
    if limit:
        rows = _preview(rows, c.hint, width - 2, limit=limit)
    return [(f"{MUTED}${RST} " if i == 0 else "  ") + r for i, r in enumerate(rows)]


def bash_exit_code(content: str) -> int:
    """The exit code a shell result reports (0 when it does not say otherwise)."""
    m = _render()._EXIT_RE.match(sanitize(content or "").lstrip())
    return int(m.group(1)) if m else 0


def exit_text(code: int) -> str:
    """'exit 1', or for a command that a signal ended 'killed by SIGKILL'."""
    try:
        return f"killed by {signal.Signals(-code).name}" if code < 0 else f"exit {code}"
    except ValueError:
        return f"exit {code}"


def is_failed(c: CardCall) -> bool:
    if c.state != "done":
        return False
    if c.is_error:
        return True
    return c.name in _BASH_TOOLS and bash_exit_code(c.content) != 0


_DECLINED_RESULT = "User declined this action."


def _plain_decline(c: CardCall) -> bool:
    """You answered No without a note: the card says so once, so the result text adds nothing."""
    return c.is_error and str(c.content or "").strip() == _DECLINED_RESULT


def result_summary(c: CardCall) -> str:
    """A short fact about the result for the run line ('15 dirs, 11 files', '42 lines'); '' for most tools."""
    if c.name in _BASH_TOOLS or c.name in _DIFF_TOOLS or c.is_error:
        return ""
    render = _render()
    try:
        text = render._tool_summary(c.registry, c.name, c.inp, c.content, False)
    except Exception:
        return ""
    text = (text or "").replace("directories", "dirs").replace("directory", "dir")
    return text if 0 < display_width(text) <= 36 else ""


# ─── output ────────────────────────────────────────────────────────────────

def first_error_line(lines: list[str]) -> str:
    """The line that names the problem: a Traceback's last line, else the first line that looks like an error."""
    lines = [l.strip() for l in lines if l.strip()]
    if not lines:
        return ""
    if any(l.startswith("Traceback") for l in lines):
        return lines[-1]
    for line in lines:
        if _ERROR_WORDS.search(line):
            return line
    return lines[0]


def _error_output(c: CardCall, lines: list[str], width: int) -> list[str]:
    """All of a short message; of a long one the line that names the problem, how much more there is and, for a shell
    command, its last line (a test run ends with its count). A line that comes twice in a row is shown once."""
    lines = [line for line, _ in groupby(line.strip() for line in lines if line.strip())] or ["tool failed"]
    named = lines.index(first_error_line(lines))

    def row(i: int, max_rows: int) -> list[str]:
        text = re.sub(r"^(?:error|Error|ERROR)\s*:\s*", "", lines[i]) or "tool failed"
        return _wrap(f"{ERROR}{text}{RST}" if i == named else f"{MUTED}{lines[i]}{RST}", width, max_rows)

    if len(lines) <= OUTPUT_ROWS:
        return [r for i in range(len(lines)) for r in row(i, 2 if i == named else 1)][:OUTPUT_ROWS + 1]
    end = row(len(lines) - 1, 1) if c.name in _BASH_TOOLS and named != len(lines) - 1 else []
    return row(named, 2) + [_pointer(len(lines) - 1 - len(end), c.hint, " lines")] + end


def _names_row(names: list[str], width: int, hint: str) -> str:
    """Names on one row as far as they fit, then '… +N more · /output K'."""
    sep = "  "
    shown: list[str] = []
    for i, name in enumerate(names):
        trial = sep.join(shown + [name])
        left = len(names) - len(shown) - 1
        room = width - (2 + _pointer_width(left, hint) if left else 0)
        if display_width(trial) > room:
            break
        shown.append(name)
    if not shown:
        shown = [shorten_path(names[0], max(8, width - (2 + _pointer_width(len(names) - 1, hint) if len(names) > 1 else 0)))]
    styled = "  ".join(f"{PRIMARY}{n}{RST}" if n.endswith("/") else f"{TEXT}{n}{RST}" for n in shown)
    left = len(names) - len(shown)
    return styled + (f"  {_pointer(left, hint)}" if left else "")


def _ls_names(lines: list[str]) -> list[str]:
    names = []
    for line in lines:
        if not line.strip() or line.startswith(("...", "(", "[")):
            continue
        text = line.rstrip()
        if "├" in text or "└" in text:
            text = _TREE_PREFIX_RE.sub("", text)
        names.append(_SIZE_SUFFIX_RE.sub("", text.strip()))
    return [n for n in names if n]


def _shell_text(c: CardCall) -> tuple[list[str], int]:
    """(what a shell command printed, its exit code), without the lines Axon adds for the model."""
    render = _render()
    text = render._split_file_changes(sanitize(c.content or ""))[0].strip("\n")
    m = render._EXIT_RE.match(text.lstrip())
    code = 0
    if m:
        code = int(m.group(1))
        text = text.lstrip()[m.end():]
    return _text_lines("\n".join(line for line in text.rstrip().splitlines()
                                 if not (render._CWD_NOTE_RE.match(line.strip()) or render._NO_OUTPUT_RE.match(line.strip())))), code


def _shell_changes(c: CardCall, width: int, limit: int) -> list[str]:
    """The files a shell command changed: a totals row and one row per file (at most *limit* files)."""
    render = _render()
    changes = list(c.inp.get("_changes") or ()) if isinstance(c.inp, dict) else []
    changes = changes or render._split_file_changes(sanitize(c.content or ""))[1]
    rows = render._cards.file_change_rows(changes, width, 1, c.hint) if changes else []
    if len(rows) > 1 + limit:
        rows = rows[:1 + limit] + [_pointer(len(rows) - 1 - limit, c.hint, " files")]
    return [_fit(r, width) for r in rows]


def _bash_output(c: CardCall, width: int) -> list[str]:
    lines, code = _shell_text(c)
    if code or c.is_error:
        return _error_output(c, lines, width) if lines else []
    changed = _shell_changes(c, width, CHANGED_FILE_ROWS)
    if not lines:
        return changed or [f"{MUTED}(no output){RST}"]
    return _preview([f"{TEXT}{line}{RST}" for line in lines], c.hint, width, limit=OUTPUT_ROWS if changed else SHELL_ROWS,
                    last=0 if changed else 1) + changed


def _grep_output(c: CardCall, width: int) -> list[str]:
    lines = _text_lines(c.content)
    if not lines or lines[0].startswith("No matches"):
        return [f"{MUTED}no matches{RST}"]
    rows = []
    for line in lines:
        if line.startswith(("Found ", "[", "--")):
            continue
        line = tidy_paths(line, c.workspace)
        m = _GREP_HIT_RE.match(line)
        if m:
            rows.append(f"{INFO}{m.group(1)}:{m.group(2)}{RST}  {TEXT}{m.group(3).strip()}{RST}")
        else:
            rows.append(f"{TEXT}{line.strip()}{RST}")
    return _preview(rows or [f"{MUTED}no matches{RST}"], c.hint, width, " matches")


def _read_output(c: CardCall, width: int) -> list[str]:
    lines = _text_lines(c.content)
    numbered = [m for m in (_NUMBERED_RE.match(l) for l in lines) if m]
    if numbered and len(numbered) >= len(lines) // 2:
        num_w = len(str(numbered[-1].group(1)))
        rows = [f"{MUTED}{m.group(1).rjust(num_w)}{RST}  {TEXT}{m.group(2).rstrip()}{RST}" for m in numbered]
        return _preview(rows, c.hint, width)
    return _preview([f"{TEXT}{l}{RST}" for l in lines] or [f"{MUTED}(empty){RST}"], c.hint, width)


def _web_search_output(c: CardCall, width: int) -> list[str]:
    lines = _text_lines(c.content)
    titles = [m.group(1).strip() for m in (re.match(r"^\d+\.\s+(.*)$", l) for l in lines) if m]
    if not titles:
        return _preview([f"{TEXT}{l}{RST}" for l in lines] or [f"{MUTED}(no output){RST}"], c.hint, width)
    return _preview([f"{TEXT}{t}{RST}" for t in titles], c.hint, width, " results")


def _diff_sign(row: str) -> str:
    m = re.match(r"^\s*\d*\s+([+-])(?:\s|$)", strip_ansi(row))
    return m.group(1) if m else ""


def _collapse_diff(body: list[str], limit: int) -> tuple[list[str], int]:
    """The first *limit* changed lines of a diff (half removed, half added when both exist), in order, and
    how many rows were left out. A diff that fits is returned as it is, context rows included."""
    if len(body) <= limit:
        return body, 0
    removed = [i for i, row in enumerate(body) if _diff_sign(row) == "-"]
    added = [i for i, row in enumerate(body) if _diff_sign(row) == "+"]
    take_removed = min(len(removed), max(limit // 2, limit - len(added)))
    take_added = min(len(added), limit - take_removed)
    keep = sorted(removed[:take_removed] + added[:take_added]) or list(range(limit))
    return [body[i] for i in keep], len(body) - len(keep)


def _generic_output(c: CardCall, width: int) -> list[str]:
    render = _render()
    lines = _text_lines(c.content)
    if not lines:
        return [f"{MUTED}(no output){RST}"]
    found = render._cards.find_json(c.content)
    if found:
        pretty = found[1].splitlines()
        shape = f"{TEXT}{render._json_shape(found[1])}{RST}"
        rows = [shape] + [f"{MUTED}{l.strip()}{RST}" for l in pretty[1:2] if l.strip() not in ("{", "[")]
        if len(pretty) > 3:
            rows.append(_pointer(len(pretty) - 1, c.hint, " lines"))
        return [_fit(r, width) for r in rows[:OUTPUT_ROWS]]
    return _preview([f"{TEXT}{l}{RST}" for l in lines], c.hint, width)


def _answers(c: CardCall) -> list[tuple[str, str]]:
    """(question, answer) of an AskUserQuestion that was answered."""
    return re.findall(r'^- "(.*)" -> (.*)$', sanitize(c.content or ""), re.M) if c.name == "AskUserQuestion" and c.state == "done" else []


def _question_rows(c: CardCall, width: int) -> list[str]:
    """The opened block of a question: each one, what could be chosen, and what was."""
    picked, rows = dict(_answers(c)), []
    for q in (c.inp.get("questions") or []) if isinstance(c.inp, dict) else []:
        text = " ".join(sanitize(str(q.get("question") or "")).split()) if isinstance(q, dict) else ""
        if not text:
            continue
        rows += _wrap(f"{TEXT}{text}{RST}", width, 100)
        for option in q.get("options") or []:
            label, about = (option.get("label"), option.get("description")) if isinstance(option, dict) else (option, "")
            rows += _wrap(f"  {SUBTLE}{glyph('dot')}{RST} {MUTED}{sanitize(str(label))}{f': {sanitize(str(about))}' if about else ''}{RST}", width, 3)
        if text in picked:
            rows += _wrap(f"{SUCCESS}{glyph('arrow')}{RST} {TEXT}{picked[text]}{RST}", width, 100)
    return rows


def output_rows(c: CardCall, width: int) -> list[str]:
    """The result preview: at most OUTPUT_ROWS rows (a diff card: its header and DIFF_BODY_ROWS changed lines)."""
    if c.state != "done":
        return []
    name = c.name
    text = sanitize(c.content or "")
    if name == "ExitPlanMode" and text.startswith("The user approved the plan"):
        return ["Plan approved"]             # the question just showed the plan itself
    if name in _SUBAGENT_TOOLS or name == "ExitPlanMode":
        return _generic_output(c, width) if not c.is_error else _error_output(c, _text_lines(text), width)
    if name in _LIST_TOOLS and not c.is_error:
        return []                            # the list itself is under the spinner; a click opens the plan of this step
    if name in _BASH_TOOLS:
        return _bash_output(c, width)
    if c.is_error:
        return _error_output(c, _text_lines(text), width)
    if name in _DIFF_TOOLS:
        return _diff_preview(c, width)[1]
    lines = _text_lines(text)
    if name == "AskUserQuestion":
        return [r for q, a in _answers(c) for r in _wrap(f"{MUTED}{q} {glyph('arrow')}{RST} {TEXT}{a}{RST}", width, ANSWER_ROWS)] or _generic_output(c, width)
    if name in _LS_TOOLS:
        names = _ls_names(lines)
        return [_names_row(names, width, c.hint)] if names else [f"{MUTED}(empty directory){RST}"]
    if name == "Glob":
        if not lines or lines[0].startswith("No files"):
            return [f"{MUTED}no files matched{RST}"]
        names = [l.strip() for l in lines if l.strip() and not l.startswith("[")]
        return [_names_row(names, width, c.hint)]
    if name in _GREP_TOOLS:
        return _grep_output(c, width)
    if name in _READ_TOOLS:
        return _read_output(c, width)
    if name == "WebSearch":
        return _web_search_output(c, width)
    return _generic_output(c, width)


# ─── the block ─────────────────────────────────────────────────────────────

def _one_row(rows: list[str], width: int, hint: str = "") -> list[str]:
    """The preview squeezed to one row: the first row, with the '+N more' pointer behind it when there is room."""
    if len(rows) <= 1:
        return rows
    cut = next((m for m in (re.search(r"\+(\d+) more", strip_ansi(r)) for r in rows) if m), None)
    left = len(rows) - 2 + int(cut.group(1)) if cut else len(rows) - 1
    where = f" {glyph('dot')} {hint}" if hint else ""
    short = f"{SUBTLE}+{left}{where}{RST}"
    return [truncate(rows[0], max(8, width - display_width(short) - 2)) + "  " + short]


def _secs(seconds: float | None) -> str:
    return _elapsed(float(seconds)) if seconds is not None and float(seconds) >= SHOW_SECS_FROM else ""


def _fit_target(target: str, room: int) -> str:
    """*target* cut to *room* columns: a path keeps its tail (the file name), anything else its start."""
    if display_width(target) <= room:
        return target
    ellipsis = glyph("ellipsis")
    if " " not in target and ("/" in target or "\\" in target) and room > 1:
        tail = target
        while tail and display_width(tail) > room - 1:
            tail = tail[1:]
        return ellipsis + tail
    return truncate(target, max(1, room))


def _diff_stat(first_row: str) -> str:
    """'+1 −1' (coloured) from a diff card's header row, with 'created' / 'overwrote' in front when it says so."""
    plain = strip_ansi(first_row)
    pieces = [p.strip() for p in plain.split(f" {glyph('dot')} ")]
    verb = next((v for v in ("Created", "Overwrote") if v in pieces[0]), "")
    stat = next((p for p in pieces[1:] if re.match(r"^[+\-−]\d", p)), "")
    if not stat:
        changed = next((p for p in pieces[1:] if p == "no changes"), "")
        return " ".join(x for x in (verb.lower(), changed) if x)
    words = []
    for word in stat.split():
        if word[1:] == "0":
            continue
        words.append(f"{SUCCESS}{word}{RST}" if word.startswith("+") else (f"{ERROR}{word}{RST}" if word[0] in "-−" else word))
    return (f"{MUTED}{verb.lower()}{RST} " if verb else "") + " ".join(words)


def _diff_preview(c: CardCall, width: int) -> tuple[str, list[str]]:
    """(the '+3 −1' for the header row, the changed lines)."""
    rows = _render().summarize_tool_result(c.name, dict(c.inp), c.content, False, width, detail=1)
    if not rows:
        return "", []
    created = "Created" in strip_ansi(rows[0])[:12]          # a new file: its first lines, not a 'diff'
    shown, hidden = _collapse_diff(rows[1:], DIFF_BODY_ROWS)
    if created:
        shown = [_quiet(r) for r in shown]
    return _diff_stat(rows[0]), [_fit(r, width) for r in shown] + ([_pointer(hidden, c.hint, " lines")] if hidden else [])


def _quiet(row: str) -> str:
    """A preview row with its body text muted, so the header rows carry the eye (errors keep their colour)."""
    return row.replace(TEXT, MUTED) if TEXT else row


def _tails(c: CardCall, fact: str) -> list[str]:
    """What follows the argument on the header row, longest first (a narrow window takes a shorter one)."""
    clock = _elapsed(int(c.duration)) if (c.duration or 0) >= 60 else f"{int(c.duration)}s" if c.duration is not None else ""
    secs = clock if c.background else _secs(c.duration)
    dot = f" {glyph('dot')} "
    if c.state == "queued":
        return [""]
    if c.background and not is_failed(c):
        said = [c.background] + ([fact] if fact else [])
        return [f"{MUTED}{dot.join([*words, clock] if clock else words)}{RST}" for words in (said, said[:1])] + [f"{MUTED}{clock}{RST}", ""]
    if c.state == "running":                      # whole seconds: the row changes once a second
        return [f"{MUTED}{clock}{RST}" if (c.duration or 0) >= 1 else "", ""]
    if c.state == "stopped":
        return [f"{ERROR}{STOPPED}{RST}", f"{ERROR}stopped{RST}"]
    if is_failed(c):
        blocked = (_decision.short_allowed(c.allowed) or "").startswith(("denied", "declined"))
        word = "declined by you" if _plain_decline(c) else "blocked" if blocked else "failed"
        code = bash_exit_code(c.content) if c.name in _BASH_TOOLS else 0
        took = [secs] if secs and not _plain_decline(c) else []     # nothing ran: the time was yours, reading the question
        full = [word] + ([exit_text(code)] if code else []) + took
        return [f"{ERROR}{dot.join(full)}{RST}", f"{ERROR}{dot.join([word] + took)}{RST}", f"{ERROR}{word}{RST}"]
    timing = f"{MUTED}{secs}{RST}" if secs else ""
    with_fact = f"{MUTED}{fact}{RST}" + (f"{MUTED}{dot}{RST}{timing}" if timing else "") if fact else ""
    return [t for t in (with_fact, timing) if t] + [""]


def _without_subagent_banner(c: CardCall, facts: bool = True) -> CardCall:
    """A subagent's report without its '[Subagent #1 Result (...) | N tokens ...]:' line, and without the '[Run: ...]' line
    at its end when *facts* is off."""
    if c.name not in _SUBAGENT_TOOLS or c.is_error:
        return c
    text = sanitize(c.content or "").lstrip()
    if not facts:
        text = _render()._SUB_RUN_RE.sub("", text)
    first, _, rest = text.partition("\n")
    return replace(c, content=rest if first.startswith("[Subagent #") and rest.strip() else text)


def _as_it_stands(c: CardCall, full: bool) -> CardCall:
    """A call that went on in the background: its result only tells the model so, what counts is how the work stands now."""
    from axon.ui.agent_panel import STARTED
    from axon.ui.subagent_monitor import _doing, _elapsed as elapsed_of
    behind = c.agent is not None and c.agent.background
    if c.state != "done" or c.is_error or not (behind or STARTED.match(c.content or "")):
        return c
    words = "in the background"
    if c.work is None:                    # printed once and never again, or a chat that was opened again: no more is known
        return replace(c, background=words, duration=None, content=c.content if full and not behind else "")
    status = str(c.work.status)
    lines = [] if behind else c.work.transcript()
    text = str(c.work.result_text or "") if behind else "\n".join(lines)
    c = replace(c, duration=elapsed_of(c.work, time.time()), content=text, background=words)
    if status in ("running", "queued", "pending"):
        return replace(c, state="running")
    if status == "cancelled":
        return replace(c, state="stopped", background=_doing(c.work)[0])
    code = re.search(r"code (-?\d+)$", str(getattr(c.work, "state", "") or ""))
    if status == "error" and code:        # in the words of a command that was waited for: read by bash_exit_code, taken out by _shell_text
        return replace(c, content=f"Command exited with non-zero code {code.group(1)}.\nOutput:\n{text}")
    return replace(c, is_error=status == "error", background=AT_LIMIT if status == "exhausted" else "finished",
                   content=text or str(getattr(c.work, "error_msg", "") or ""))


def _call_dot(c: CardCall) -> str:
    if c.state == "queued":
        return f"{SUBTLE}{glyph('circle')}{RST}"
    if c.background and c.state == "stopped":
        return f"{MUTED}{glyph('tool')}{RST}"
    if c.state == "running":
        return " " if int((c.duration or 0) / BLINK_S) % 2 else f"{PRIMARY}{glyph('tool')}{RST}"
    return f"{ERROR if c.state == 'stopped' or is_failed(c) else WARNING if c.background == AT_LIMIT else SUCCESS}{glyph('tool')}{RST}"


def _header(c: CardCall, width: int, what: str, options: list[str], fact: str) -> str:
    """'● Bash  Run the tests  failed · exit 1 · 3.4s' on one row of *width* columns."""
    label = _NAMES.get(c.name) or _render().tool_label(c.name)
    if display_width(label) > max(10, width // 3):
        label = truncate(label, max(10, width // 3))
    head = f"{_call_dot(c)} {BOLD}{TEXT}{label}{RST}"
    used = display_width(head)
    tails = _tails(c, fact)
    tail = tails[-1]
    for option in tails:            # keep the facts while the argument still gets a fair share of the row
        if width - used - 2 - (display_width(option) + 2 if option else 0) >= min(16, display_width(what)):
            tail = option
            break
    room = width - used - 2 - (display_width(tail) + 2 if tail else 0)
    if c.name in _SUBAGENT_TOOLS and display_width(what) > room:
        what = what.rsplit(f" {glyph('dot')} ", 1)[0]          # its kind goes before its name is cut
    if what and room > 0:
        shown = _fit_target(what, room)
        path = str(c.inp.get("path") or c.inp.get("file_path") or "") if c.name in _DIFF_TOOLS | _READ_TOOLS and isinstance(c.inp, dict) else ""
        linked = _render().make_clickable_custom(shown, path) if path and "\n" not in path else shown      # cmd/ctrl+click opens the file
        head += f"  {MUTED if c.state == 'queued' else TEXT}{linked}{RST}"
        extra = "  ".join(options)
        if extra and display_width(shown) + 2 + display_width(extra) <= room:
            head += f"  {MUTED}{extra}{RST}"
    return truncate(head + (f"  {tail}" if tail else ""), width)


def _live_rows(c: CardCall, width: int, limit: int) -> list[str]:
    """The last rows a call has printed that has no result (yet)."""
    lines = [line for line in _text_lines(c.content) if line.strip()]
    return [_fit(f"{MUTED}{line}{RST}", width) for line in lines[-limit:]]


def _current_item(inp: dict[str, Any]) -> str:
    """The step of a plan that is being done now, else how many there are."""
    items = [i for i in inp.get("todos") or [] if isinstance(i, dict)]
    now = next((i for i in items if i.get("status") == "in_progress"), None)
    return " ".join(sanitize(str(now.get("content") or "")).split()) if now else _render()._plural(len(items), "item")


def _list_change(c: CardCall, inp: dict[str, Any]) -> tuple[str, str]:
    """(task, what happened to it) of a call that adds, changes or reads single tasks."""
    lines = _text_lines(sanitize(c.content or "")) if c.state == "done" and not c.is_error else []
    if c.name == "TaskList":
        return "", _render()._plural(len([line for line in lines if line.startswith("#")]), "task") if lines else ""
    known = re.search(r"#(\S+?):? (?:\[\w+\] )?(.+)", lines[0]) if lines else None
    task = " ".join(sanitize(str(inp.get("subject") or "")).split()) or (known[2] if known else f"#{sanitize(str(inp['taskId']))}" if inp.get("taskId") else "")
    if not lines or c.name == "TaskGet":
        return task, ""
    done = {"in_progress": "started", "completed": "done", "deleted": "deleted", "pending": "put back"}
    return task, "added" if c.name == "TaskCreate" else done.get(str(inp.get("status") or ""), "changed")


def _agent_rows(agent: Any, width: int, limit: int = 0) -> list[str]:
    """What a subagent did: its last *limit* calls and problems, or with 0 all of its work and its report."""
    entries = [e for e in list(agent.timeline) if e.get("kind") != "step"]        # 'step': one more request to the model
    if limit:
        last = [e for e in entries if e.get("kind") in ("tool", "retry", "error")][-limit:]
        return [_fit(f"{ERROR if e.get('is_error') else MUTED}{sanitize(strip_ansi(str(e.get('text') or '')))}{RST}", width) for e in last]
    from types import SimpleNamespace

    from axon.ui.subagent_monitor import transcript_lines
    rows = transcript_lines(SimpleNamespace(timeline=entries, live_logs=["starting"], status=agent.status, result_text=agent.result_text,
                                            worktree_note=agent.worktree_note), width + 4)
    return [r.removeprefix("    ") for r in rows]


def _agent_facts(agent: Any) -> str:
    """'3 tool calls · 18.5k tokens'."""
    if agent.status in ("running", "queued", "pending"):
        return ""
    render = _render()
    calls, tokens = int(agent.run_tool_calls or agent.tool_calls or 0), int(agent.run_tokens or agent.tokens_consumed or 0)
    return f" {glyph('dot')} ".join([render._plural(calls, "tool call")] + ([f"{render._fmt_tokens(tokens)} tokens"] if tokens else []))


def _task_rows(inp: dict[str, Any], width: int) -> list[str]:
    """What a subagent was asked to do, as text, and the settings of the call that are not the usual ones."""
    task = str(inp.get("prompt") or inp.get("subtask") or "")
    rows = [f"{MUTED}{r}{RST}" for line in sanitize(task).strip().splitlines() for r in _wrap_plain(line, width, 10_000) or [""]]
    between = f" {glyph('dot')} "
    rest = [f"{k.replace('_', ' ')} {v}" for k, v in inp.items()
            if k not in ("prompt", "subtask", "description", "subagent_type", "run_in_background") and v not in (None, "", False)]
    return rows + (_wrap(f"{SUBTLE}{sanitize(between.join(rest))}{RST}", width, 2) if rest else [])


def _full_body(c: CardCall, width: int, command: list[str]) -> list[str]:
    """Everything below the header of an opened block: the input the header does not show, then the whole output."""
    render = _render()
    inp = c.inp if isinstance(c.inp, dict) else {}
    shell, diff = c.name in _BASH_TOOLS, c.name in _DIFF_TOOLS
    shown = {k: v for k, v in inp.items() if not (diff and k in render._BODY_KEYS)}      # the diff has them
    if c.name == "AskUserQuestion" and not c.is_error and (rows := _question_rows(c, width)):
        return rows
    rows = command if shell else _task_rows(inp, width) if c.name in _SUBAGENT_TOOLS else render.tool_input_rows(c.name, shown, width, 3)
    out: list[str] = []
    lines: list[str] = []
    if c.agent is not None:
        out = _agent_rows(c.agent, width)
    elif c.state in ("running", "stopped"):
        lines = _text_lines(c.content)
        if len(lines) > LIVE_BLOCK_ROWS:
            out = [f"{SUBTLE}{glyph('ellipsis')} {len(lines) - LIVE_BLOCK_ROWS:,} earlier lines{RST}"]
            lines = lines[-LIVE_BLOCK_ROWS:]
    elif c.state == "done" and not _plain_decline(c):
        card = None if shell or c.is_error else render.full_card_rows(c.name, inp, c.content, width)
        if card is not None:
            out = card[1:] if diff else card                # the header row has the file and its '+3 −1'
        else:
            lines = _shell_text(c)[0] if shell else _text_lines(_without_subagent_banner(c).content)
    for line in lines:
        out += hard_wrap_ansi(f"{TEXT}{line}{RST}", width) or [""]
    if c.state == "done" and shell:
        out += _shell_changes(c, width, 1000)
    if c.state == "done" and not out and not _plain_decline(c):
        out = [f"{MUTED}(no output){RST}"]
    return rows + ([""] if rows and out and not shell else []) + out


def call_rows(c: CardCall, width: int, preview: bool = True, full: bool = False, live_rows: int = LIVE_ROWS) -> list[str]:
    """One call as rows of at most *width* columns: '● name  what it does  facts', then what is known of it.

    *preview* adds the command and the first rows of the result (without it only a failure says more than its
    header row); *full* is the opened block, with all of the input and the output."""
    width = max(20, width)
    body_w = max(12, width - GUTTER - 1)                # tinted rows end where the rules around the prompt do
    c = _as_it_stands(c, full)
    if c.background and not full:
        live_rows = 1                  # it runs beside the conversation: its last line is enough
    inp = c.inp if isinstance(c.inp, dict) else {}
    failed, shell, diff = is_failed(c), c.name in _BASH_TOOLS, c.name in _DIFF_TOOLS
    if kind := getattr(c.agent, "agent_type", ""):
        inp = {**inp, "subagent_type": kind}        # by the name it has in the list under the prompt
    what = _current_item(inp) if c.name == "TodoWrite" else tidy_paths(_render().tool_target(c.name, inp), c.workspace)
    command: list[str] = []
    answers = _answers(c)
    if len(answers) == 1 and display_width("".join(answers[0])) <= width - 24:
        what = f"{answers[0][0]} {glyph('arrow')} {answers[0][1]}"
    elif preview and answers:
        what = ""                      # each question stands in front of its answer
    if shell:
        what = " ".join(sanitize(strip_ansi(str(inp.get("description") or ""))).split())
        lines = _command_lines(c)
        whole = not what and len(lines) == 1 and display_width(lines[0]) <= width - 24
        if whole or not (what or preview) and lines:
            what = f"$ {lines[0]}"                   # the same open and closed: what was clicked stays where it is
        if not whole and (preview or full):
            command = _command_rows(c, body_w, 0 if full else COMMAND_ROWS)
    fact, out = "", []
    change = ""
    if c.name in _LIST_TOOLS - {"TodoWrite"}:
        what, change = _list_change(c, inp)
    if c.state in ("running", "stopped"):
        out = _agent_rows(c.agent, body_w, live_rows) if c.agent is not None else _live_rows(c, body_w, live_rows)
    elif c.state == "done" and not _plain_decline(c) and (c.content or not c.background):
        if diff and not failed:
            fact, out = _diff_preview(c, body_w)
        else:
            out = output_rows(_without_subagent_banner(c, facts=False), body_w)
        if not failed and not diff:
            if len(out) == 1 and strip_ansi(out[0]).strip() in _EMPTY_NOTES:
                fact, out = strip_ansi(out[0]).strip().strip("()"), []
            fact = change or (_agent_facts(c.agent) if c.agent is not None else result_summary(c).split(f" {glyph('dot')} ")[0] or fact)
            out = [] if c.name in _READ_TOOLS or answers and what else [_quiet(r) for r in out]      # the header says it
        if width < SHOW_PREVIEW_FROM and not diff and not answers:
            out = _one_row(out, body_w, c.hint)
    body = _full_body(c, body_w, command) if full else command + (out if preview or failed else [])
    body += [r for line in (c.notes if full else c.notes[:2]) if full or "blocked" in line or glyph("warn") in line
             for r in _wrap(f"{MUTED}{sanitize(strip_ansi(line))}{RST}", body_w, 1)]
    options = input_options(c.name, inp) if width >= SHOW_OPTIONS_FROM and c.name not in _SUBAGENT_TOOLS | _LIST_TOOLS and not full else []
    mark = f"  {SUBTLE}{glyph('result')}{RST}" + " " * (GUTTER - 2 - display_width(glyph("result")))
    return [_header(c, width, what, options, fact)] + [(mark if i == 0 else " " * GUTTER) + r for i, r in enumerate(body)]


# ─── what ended in the background ──────────────────────────────────────────

_FOR_THE_MODEL = re.compile(r"</?command-output>|<[^<>]*untrusted[^<>]*>|\[(?:Subagent #|Run: ).*|(?:Exit code|Command): .*|Last lines:|"
                            r"It printed nothing\.")


def notice_rows(text: str, width: int) -> list[str]:
    """A message about background work, for the person: '● Background command "Build" (bash_1) finished after 8s', then what
    came with it (the last lines it printed, a report) without the parts that only the model needs."""
    first, _, rest = sanitize(strip_ansi(text or "")).partition("\n")
    said = first.strip("[]")
    color = ERROR if re.search(r" (?:failed|was killed)\b", said) else SUCCESS if re.search(r" (?:finished|completed)\b", said) else MUTED
    head = [f"{color}{glyph('tool')}{RST} " if i == 0 else "  " for i in range(3)]
    rows = [head[i] + r for i, r in enumerate(_wrap(f"{TEXT}{said}{RST}", max(12, width - 2), 3))]
    lines = [line for line in rest.splitlines() if not _FOR_THE_MODEL.fullmatch(line.strip())]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    body = [r for line in lines for r in hard_wrap_ansi(f"{MUTED}{tidy_paths(line.expandtabs(4))}{RST}", max(12, width - GUTTER)) or [""]]
    mark = f"  {SUBTLE}{glyph('result')}{RST}" + " " * (GUTTER - 2 - display_width(glyph("result")))
    return rows + [(mark if i == 0 else " " * GUTTER) + r for i, r in enumerate(body)]


# ─── what the model says and thinks ─────────────────────────────────────────

def answer_dot() -> str:
    """The mark in front of what the model says, in the place of a call's dot."""
    return f"{SYNAPSE}{glyph('tool')}{RST} "


def answer_rows(text: str, width: int) -> list[str]:
    """What the model says, as it stands in the timeline: markdown rows, the dot in front of the first one."""
    from axon.ui.markdown import format_markdown
    rows = format_markdown(text, max_width=width).splitlines()
    while rows and not strip_ansi(rows[0]).strip():
        rows.pop(0)
    return [answer_dot() + r.removeprefix("  ") if i == 0 else r for i, r in enumerate(rows)]


def answer_bar() -> str:
    """The bar beside what the model says at the detailed level and in the transcript viewer."""
    return f"{SYNAPSE}{glyph('quote')}{RST}"


def thinking_label(seconds: float | None = None) -> str:
    text = "Thinking" if seconds is None else f"Thought for {_elapsed(seconds)}"
    return f"{SYNAPSE}{glyph('star')} {text}{RST}"


def thinking_rows(text: str, width: int) -> list[str]:
    """The thought as it was written: '✻ Thinking', then the text wrapped and indented, dim italic."""
    flat = " ".join(sanitize(strip_ansi(str(text or ""))).split())    # restored thinking is raw model text
    return [thinking_label()] + [f"  {DIM}{ITALIC}{r}{RST}" for r in (_wrap_plain(flat, max(20, width - 2), 10_000) if flat else [])]


__all__ = [
    "CardCall", "answer_bar", "answer_dot", "answer_rows", "call_rows", "first_error_line", "notice_rows", "output_rows", "thinking_label",
    "thinking_rows", "tidy_paths",
]
