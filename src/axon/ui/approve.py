"""
Permission prompt shown before mutating tools and shell commands run.
"""
from __future__ import annotations

import json
import sys
import time
from typing import Any, Callable, Literal

from axon import platform as plat
from axon.permissions.engine import MODE_ASKS
from axon.ui import decision_help, live_status
from axon.ui.picker import SelectItem, Selector
from axon.ui.theme import BOLD, DARK_SLATE, GOLD, MINT, ROSE, RST, SLATE, WHITE, display_width, pad, sanitize, strip_ansi, wrap_ansi


def _clean(text: Any) -> str:
    return sanitize(strip_ansi(str(text)))

# "once": this call only; "always": every call of this tool for the rest of the session (in memory);
# "rule": persist the narrow rule shown in the option label (<ws>/.axon/settings.local.json).
ApprovalResult = Literal["once", "always", "rule", "deny"]

# Tools whose narrow rule does not depend on the workspace path (the label can show it exactly).
_RULE_TOOLS = ("Bash", "Git", "WebFetch", "Http")

_SUBAGENT_TOOLS = ("Task", "Agent")

# Letter shortcuts accepted by the picker (and the plain-text fallback).
_KEYS = {"y": "once", "a": "always", "n": "deny"}

# Answers that can carry a comment for the model, and the prompts that do not offer the field.
_COMMENT_ANSWERS = {"once": "Yes", "deny": "No"}
_NO_COMMENT_TOOLS = frozenset({"WebFetch", "Http"})
_COMMENT_MAX = 4000


class Answer(str):
    """An approval answer with the note the person typed. It compares as the plain answer, so every caller and
    approver in between keeps working; the agent loop reads ``comment``."""
    comment: str

    def __new__(cls, value: str, comment: str = "") -> "Answer":
        self = super().__new__(cls, value)
        self.comment = comment
        return self


class _CommentField:
    """The comment field of the permission prompt. Tab on Yes or No opens it; Enter answers that option with the
    comment; Tab or Shift+Tab closes it and keeps the text for when that option is answered. Open, it takes every key,
    so nothing typed into it can answer the prompt by accident; Esc declines, as it always does here."""

    def __init__(self, footer: str) -> None:
        self.footer = footer
        self.open_on: str | None = None
        self.notes: dict[str, str] = {}

    def _show(self, sel: Selector) -> None:
        if self.open_on is None:
            sel._prompt = None
            sel.footer = self.footer
            return
        room = max(10, plat.term_size()[0] - 30)
        sel._prompt = (f"{GOLD}Comment on {_COMMENT_ANSWERS[self.open_on]}:{RST} ", self.notes.get(self.open_on, "")[-room:])
        sel.footer = "enter answer with the comment · tab close, keep the text · esc deny"

    def extra_lines(self, sel: Selector) -> list[str]:
        return [f"    {SLATE}Comment on {_COMMENT_ANSWERS[k]}: {plat.truncate_ansi(_clean(v), max(20, plat.term_size()[0] - 24))}{RST}"
                for k, v in self.notes.items() if v.strip() and k != self.open_on]

    def on_key(self, sel: Selector, key: str) -> bool:
        """True when the key belongs to the field (the Tab that opens it included)."""
        if self.open_on is None:
            current = sel.current()
            if key != "tab":
                return False
            if current is not None and current.value in _COMMENT_ANSWERS:
                self.open_on = current.value
                self._show(sel)
            return True
        if key in ("esc", "ctrl-c"):
            self.notes.clear()
            sel._prompt = None
            sel.finish(None)
        elif key == "enter":
            sel._prompt = None
            sel.finish(sel.current())
        elif key in ("tab", "shift-tab"):
            self.open_on = None
        elif key == "backspace":
            self.notes[self.open_on] = self.notes.get(self.open_on, "")[:-1]
        elif key == "ctrl-u":
            self.notes[self.open_on] = ""
        else:
            text = sanitize(key[len(plat.PASTE_PREFIX):].replace("\n", " ")) if key.startswith(plat.PASTE_PREFIX) else key
            if key.startswith(plat.PASTE_PREFIX) or (len(key) == 1 and key >= " "):
                self.notes[self.open_on] = (self.notes.get(self.open_on, "") + text)[:_COMMENT_MAX]
        self._show(sel)
        return True


def call_words(tool_name: str, args: Any) -> tuple[str, list[tuple[str, str]]]:
    """A call as a person reads it before allowing it: its name, and its whole input as (name, value) rows. A value that
    needs no name, like the task of a subagent, has none. The terminal, the page and the Chrome panel ask with these."""
    from axon.ui.render import tool_label
    args = args if isinstance(args, dict) else {"input": args}
    if tool_name not in _SUBAGENT_TOOLS:
        name, first, said = tool_label(tool_name), [], ()
    else:
        about = [args.get("description"), args.get("subagent_type"), "in the background" if args.get("run_in_background") else ""]
        name, first = "a subagent", [" · ".join(str(a) for a in about if a), str(args.get("prompt") or "")]
        said = ("description", "subagent_type", "run_in_background", "prompt")
    rest = [(str(k), v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)) for k, v in args.items() if k not in said]
    return name, [("", text) for text in first if text] + rest


def narrow_rule_label(tool_name: str, args: dict[str, Any]) -> str:
    """The exact rule a "rule" approval would save, e.g. ``Bash(git status:*)`` ('' when unavailable)."""
    if tool_name not in _RULE_TOOLS:
        return ""
    try:
        from pathlib import Path

        from axon.permissions.engine import PermissionEngine
        return str(PermissionEngine.narrow_rule_for(tool_name, args if isinstance(args, dict) else {}, Path.cwd()))
    except Exception:
        return ""


def session_label(tool_name: str, args: dict[str, Any]) -> str | None:
    """What "don't ask again this session" covers for this call, as the permission engine will apply it, or None
    when it can remember nothing for it. An engine that cannot say allows every call of the tool."""
    from pathlib import Path

    from axon.permissions.engine import PermissionEngine
    rule_for = getattr(PermissionEngine, "session_rule_for", None)
    every = "all edits" if tool_name == "Edit" else "every subagent" if tool_name in _SUBAGENT_TOOLS else f"every {call_words(tool_name, {})[0]} call"
    if not callable(rule_for):
        return every
    try:
        rule = rule_for(tool_name, args if isinstance(args, dict) else {}, Path.cwd())
    except Exception:
        return None
    if rule is None:
        return None
    if not rule.pattern:
        return every
    if getattr(rule, "exact", False):
        return "this exact command"
    return f"`{_clean(rule.pattern).removesuffix(':*').removeprefix('domain:')}`"


_answered = 0          # questions answered since several calls began to wait at once


def _queue_mark(waiting: Callable[[], int] | None) -> str:
    """"2 of 5" when more than one call waits for an answer, else ""."""
    global _answered
    try:
        open_now = max(1, waiting()) if waiting is not None else 1
    except Exception:
        open_now = 1
    total = _answered + open_now
    _answered = _answered + 1 if open_now > 1 else 0
    return f"{total - open_now + 1} of {total}" if total > 1 else ""


def _diff_preview(tool_name: str, args: dict[str, Any], width: int) -> list[str]:
    """The compact diff of an edit or write (the same rows the result card shows afterwards); [] when none."""
    try:
        from axon.ui import diff_view
        return diff_view.approval_rows(tool_name, args, width, indent="    ")
    except Exception:
        return []


_COMMAND_ROWS = 200


def _whole(text: Any, width: int, lead: str, style: str, limit: int = _COMMAND_ROWS) -> list[str]:
    """What you are asked to allow, never cut without saying so."""
    rows = [r for line in str(text).splitlines() or [""] for r in wrap_ansi(_clean(line).expandtabs(4), width)]
    shown = [f"    {lead if i == 0 else ' ' * len(strip_ansi(lead))}{style}{r}{RST}" for i, r in enumerate(rows[:limit])]
    if len(rows) > limit:
        shown.append(f"    {ROSE}{len(rows) - limit} more lines are not shown here{RST}")
    return shown


def _detail_lines(tool_name: str, args: dict[str, Any], reason: str) -> list[str]:
    cols = plat.term_size()[0]
    width = max(20, cols - 8)
    lines: list[str] = []
    if tool_name == "Bash":
        lines += _whole(args.get("command", ""), width, f"{GOLD}${RST} ", WHITE + BOLD)
        if args.get("description"):
            lines += _whole(args["description"], width, "", SLATE)
        if plat.IS_WINDOWS:              # which of its shells reads the command
            lines.append(f"    {DARK_SLATE}runs in {plat.shell_name()}{RST}")
    elif ("path" in args or "file_path" in args) and (preview := _diff_preview(tool_name, args, cols - 4)):
        lines += preview
    else:
        rows = call_words(tool_name, args)[1]
        names = min(20, max((display_width(_clean(k)) for k, _ in rows), default=0))
        for i, (k, v) in enumerate(rows):
            lead = f"{SLATE}{pad(_clean(k), names)}{RST}  " if k else ""
            style = WHITE if k else SLATE if i else WHITE + BOLD
            lines += _whole(v, max(20, width - display_width(strip_ansi(lead))), lead, style, limit=max(1, _COMMAND_ROWS - len(lines)))
    if reason:
        lines += _whole(reason, width, "", DARK_SLATE)
    return lines


_SETTLE_SECONDS = 0.35


def ask_approval(tool_name: str, args: dict[str, Any], reason: str = "", waiting: Callable[[], int] | None = None) -> ApprovalResult:
    """Ask the user to allow a tool call. Non-interactive sessions are denied (safe default). *waiting* says how many
    calls want an answer now, this one included."""
    try:
        interactive_in = sys.stdin.isatty()
    except Exception:
        interactive_in = False
    if not interactive_in:
        return "deny"

    try:
        from axon.ui.in_flight import paused
    except ImportError:  # pragma: no cover - same package
        import contextlib
        paused = contextlib.nullcontext  # type: ignore[assignment]

    try:
        from axon.ui.render import pause_spinners
    except (ImportError, AttributeError):
        import contextlib
        pause_spinners = contextlib.nullcontext  # type: ignore[assignment]

    comment = ""
    if reason == MODE_ASKS and not live_status.explainers_enabled():
        reason = ""                      # the mode stands under the prompt; another reason is always said
    tool_name_s = _clean(call_words(tool_name, {})[0])
    is_plan = tool_name == "ExitPlanMode"
    if is_plan:
        from axon.ui.render import format_markdown
        width = max(20, plat.term_size()[0] - 6)
        header = [f"  {GOLD}{BOLD}Axon's plan{RST}", "",
                  *(f"    {r}" for r in format_markdown("\n".join(map(_clean, str(args.get("plan") or "").splitlines())), max_width=width).splitlines()), "",
                  f"  {GOLD}{BOLD}Approve this plan?{RST}", ""]
    else:
        mark = _queue_mark(waiting)
        header = [f"  {GOLD}{BOLD}⚠ Allow {tool_name_s}?{RST}" + (f" {SLATE}{mark}{RST}" if mark else ""), *_detail_lines(tool_name, args, reason), ""]
    rule = narrow_rule_label(tool_name, args)
    covers = session_label(tool_name, args)
    session = f"don't ask again for {covers} this session"
    explain = decision_help.approval_lines(tool_name, args, reason, rule)   # what is asked, why, what each answer does
    with pause_spinners(), paused(), live_status.waiting("user", what=f"approve {tool_name_s}"):
        if plat.is_interactive():
            items = [
                SelectItem("Yes", value="once", hint="this call only · y"),
                *([SelectItem(f"Yes, and {session}", value="always", hint="a")] if covers else []),
                SelectItem("No", value="deny", hint="n · esc"),
            ]
            if is_plan:
                items = [SelectItem("Yes, start working on it", value="once", hint="leaves plan mode · y"),
                         SelectItem("No, keep planning", value="deny", hint="tab to say what to change · n · esc")]
            elif rule:
                items.append(SelectItem(f"Yes, always allow {_clean(rule)}", value="rule",
                                        hint="saved for this project (.axon/settings.local.json)"))

            pick = f"1-{len(items)} quick pick"                   # the letters stand beside the choices
            comments = None if tool_name in _NO_COMMENT_TOOLS else _CommentField(f"↑↓ move · enter choose · tab comment · {pick}")
            footer = comments.footer if comments is not None else f"↑↓ move · enter choose · {pick}"

            def on_key(sel: Selector, key: str) -> bool:
                if comments is not None and comments.on_key(sel, key):
                    return True
                value = _KEYS.get(key.lower()) if len(key) == 1 else None
                if value is None:
                    return False
                found = next((it for it in sel.items if it.value == value), None)
                if found is not None:
                    sel.finish(found)
                return True

            from axon.ui.fullscreen import passing
            take_back = passing("\n" + "\n".join(header) + "\n")
            # Keys typed while the model was working (the next message) must never answer a permission prompt:
            # a "y" or "1" in that text would allow the call. Anything that arrives before a person could have read
            # the question is dropped.
            time.sleep(_SETTLE_SECONDS)
            plat.flush_input()
            with decision_help.shown(explain):
                selector = Selector(items, title="", on_key=on_key, footer=footer,      # what is asked stands right above
                                    extra_lines=comments.extra_lines if comments is not None else None)
                selector.key_context = "Confirmation"
                chosen = selector.run()
            result: ApprovalResult = chosen.value if isinstance(chosen, SelectItem) else "deny"
            if comments is not None and isinstance(chosen, SelectItem):
                comment = comments.notes.get(result, "").strip()
            if take_back is not None and not is_plan:      # the call's own block says what it did; a plan stays to be read
                take_back()
                if result == "once" and not comment:
                    return result
        else:
            print("\n" + "\n".join(header))
            decision_help.show(explain)
            every = "" if is_plan or not covers else f"   {GOLD}[a]{RST} yes, and {session}"
            print(f"  {MINT}[y]{RST} yes ({'start working on it' if is_plan else 'this call'}){every}   {ROSE}[n]{RST} no")
            if tool_name not in _NO_COMMENT_TOOLS:
                print(f"  {SLATE}to add a note for the model: y: use staging   or   n: not on main{RST}")
            try:
                typed = input(f"  {BOLD}› {RST}").strip()
            except (KeyboardInterrupt, EOFError):
                typed = "n"
            answer, _, note = typed.partition(":")
            answer = answer.strip().lower()
            result = "once" if answer in ("y", "yes") else ("always" if answer in ("a", "always") and not is_plan and covers else "deny")
            if result != "always" and tool_name not in _NO_COMMENT_TOOLS:    # the same options take a note as in the picker
                comment = " ".join(note.split())
    label = {"once": f"{MINT}✓ Plan approved" if is_plan else f"{MINT}✓ Allowed once",
             "always": f"{GOLD}✓ Allowed for this session: {covers}",
             "rule": f"{GOLD}✓ Allowed {_clean(rule)} for this project",
             "deny": f"{ROSE}✗ Denied"}[result]
    if result != "deny" or comment:       # a plain No is said by the call's own card
        print(f"  {label}{RST}" + (f"{SLATE} · comment sent to the model: {_clean(comment)}{RST}" if comment else "") + "\n")
    return Answer(result, comment) if comment else result
