"""
Interactive prompt line editor for the Axon REPL.

Features: persistent history (~/.axon/history, prefix-filtered with ↑/↓), multi-line input
(Shift+Enter / Alt+Enter / Ctrl+J / trailing backslash / paste), slash-command menu (built-in
and custom commands), @file completion, Shift+Tab mode cycling, wide-character aware wrapping,
live resize, undo, stash, external editor, and a plain input() fallback when not on a TTY.
All key handling goes through axon.platform so it behaves the same on Windows consoles,
macOS and Linux.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axon import platform as plat
from axon.ui.picker import LiveFrame as _LiveFrame
from axon.ui.theme import (
    AMBER, BOLD, CYAN, DARK_SLATE, GOLD, GRAY_BG, MINT, PURPLE, ROSE, RST, SLATE, TEAL, UNDER, WHITE,
    glyph, term_width, whole_parts,
    PRIMARY,
)

_HAS_TERMIOS = plat.HAS_TERMIOS  # back-compat flag


class LiveFrame(_LiveFrame):
    is_prompt = True        # full-screen mode tells the prompt from a menu by this


MODES_CYCLE = ["default", "acceptEdits", "plan", "auto", "bypass"]
SWITCH_SESSION = "__SWITCH_SESSION__"
HISTORY_LIMIT = 1000

# In-process history of this session (also persisted to ~/.axon/history).
_SESSION_HISTORY: list[str] = []
_SESSION_PASTES: dict[str, dict[int, str]] = {}   # prompt text -> {chip number: stored paste id}
_STASH: "tuple[str, int, dict[int, str]] | None" = None   # Ctrl+S: text, cursor, paste chips; outlives the prompt
_CLEARED_DRAFTS: list[str] = []                    # drafts Ctrl+C or Esc Esc cleared; only this process remembers them
MAX_CLEARED_DRAFTS = 10


def remember_cleared_draft(text: str, pastes: dict[int, str] | None = None) -> None:
    """Keep a cleared draft in this session's history: Up brings it back, also after later prompts. Never saved."""
    text = text.strip()
    if not text:
        return
    if text in _SESSION_HISTORY:
        return
    _SESSION_HISTORY.append(text)
    _CLEARED_DRAFTS.append(text)
    if pastes:
        try:
            from axon.storage import store_paste
            used = {int(m.group(1)): pastes[int(m.group(1))] for m in PASTE_CHIP_RE.finditer(text) if int(m.group(1)) in pastes}
            if used:
                _SESSION_PASTES[text] = {n: store_paste(c) for n, c in used.items()}
        except (ImportError, OSError):
            pass
    while len(_CLEARED_DRAFTS) > MAX_CLEARED_DRAFTS:
        old = _CLEARED_DRAFTS.pop(0)
        if old in _SESSION_HISTORY:
            _SESSION_HISTORY.remove(old)
            _SESSION_PASTES.pop(old, None)


# ─────────────────────────────────────────────────────────────────────────────
# Styling helpers (public: used by cli/session code and tests)
# ─────────────────────────────────────────────────────────────────────────────

def safe_ansi_truncate(text: str, max_w: int) -> str:
    """Truncate to max_w visible cells without corrupting ANSI codes."""
    if plat.str_width(text) <= max_w:
        return text
    return plat.truncate_ansi(text, max_w, ellipsis="") + RST


def highlight_prompt_syntax(text: str, allow_prefix: bool = True) -> str:
    """Colour @file mentions, /commands, !shell, `code`, quotes and image tokens."""
    if not text:
        return ""
    if allow_prefix and text.startswith("!"):
        return f"{AMBER}{BOLD}!{RST}{GOLD}{BOLD}{text[1:]}{RST}"
    if allow_prefix and text.startswith("#"):
        return f"{PURPLE}{BOLD}#{RST}{PURPLE}{text[1:]}{RST}"
    if allow_prefix and text.startswith("/"):
        name, sep, rest = text.partition(" ")
        return f"{MINT}{BOLD}{name}{RST}{WHITE}{sep}{rest}{RST}"
    base = f"{RST}{WHITE}"
    styled = CHIP_RE.sub(f"{CYAN}{BOLD}\\g<0>{base}", text)
    styled = re.sub(r"((?<![\w])@[\w\-./\\:]+)", f"{CYAN}{UNDER}\\1{base}", styled)
    styled = re.sub(r"(`[^`]+`)", f"{TEAL}\\1{base}", styled)
    styled = re.sub(r"(\"[^\"\n]*\"|'[^'\n]*')", f"{PRIMARY}\\1{base}", styled)
    styled = THINK_KEYWORD_RE.sub(lambda m: f"{PURPLE}{BOLD}{m.group(0)}{base}", styled)
    return f"{WHITE}{styled}{RST}"


# Thinking keywords raise the effort for one turn (the agent loop emits ThinkingBoost).
THINK_KEYWORD_RE = re.compile(r"\b(?:ultrathink|think\s+harder|think\s+hard|megathink)\b", re.IGNORECASE)
# Zero-width and bidi-control characters that can hide text from the reader.
INVISIBLE_RE = re.compile("[\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\ufe00-\ufe0f"
                          "\U000e0000-\U000e007f\U000e0100-\U000e01ef]")


def _keeps_invisible(text: str, i: int) -> bool:
    """Characters that look invisible but carry meaning: joiners in Persian and Indic text, selectors in emoji."""
    ch, prev = text[i], text[i - 1] if i else ""
    if ch in "\u200c\u200d":
        return bool(prev) and ("\u0600" <= prev <= "\u06ff" or "\u0900" <= prev <= "\u0dff" or ord(prev) >= 0x2190)
    if "\ufe00" <= ch <= "\ufe0f":
        return bool(prev) and ord(prev) >= 0x2190
    if "\U000e0000" <= ch <= "\U000e007f":     # the tag sequence of a subdivision flag (England, Scotland, Wales)
        j = i
        while j > 0 and "\U000e0000" <= text[j - 1] <= "\U000e007f":
            j -= 1
        return j > 0 and text[j - 1] == "\U0001f3f4"
    return False


def strip_invisible(text: str) -> tuple[str, int]:
    """*text* without the characters a terminal draws as nothing, and how many were removed."""
    if not INVISIBLE_RE.search(text):
        return text, 0
    out = [c for i, c in enumerate(text) if not INVISIBLE_RE.match(c) or _keeps_invisible(text, i)]
    return "".join(out), len(text) - len(out)


def invisible_notice(n: int) -> str:
    return f"Removed {n} invisible character{'s' if n != 1 else ''} · review and press Enter to send"


ECHO_PASTE_HEAD = 3     # lines of a pasted text shown at the start in the echoed prompt
ECHO_PASTE_TAIL = 3     # ... and at the end; everything between is hidden
NOTICE_S = 4.0                # a notice hides the row with the permission mode for this long
RESTORED_PROMPT_ROWS = 40     # of one message in a restored chat: the text pasted into it is part of it there


def paste_preview(content: str, head: int = ECHO_PASTE_HEAD, tail: int = ECHO_PASTE_TAIL) -> list[str]:
    """The first and last lines of a pasted text with the middle replaced by a '… N lines hidden …' marker."""
    lines = content.strip("\n").split("\n")
    hidden = len(lines) - head - tail
    if hidden <= 1:                       # hiding one line would take more room than showing it
        return lines
    dots = glyph("ellipsis")
    return [*lines[:head], f"{dots} {hidden} lines hidden {dots}", *lines[-tail:]]


def echo_text(shown: str, pastes: dict[int, str]) -> str:
    """The prompt as echoed into the transcript: each [Pasted text #N] chip is followed by a short preview
    of that paste. What the model receives is unchanged and still complete."""
    def with_preview(match: re.Match[str]) -> str:
        content = pastes.get(int(match.group(1)))
        if content is None:
            return match.group(0)
        from axon.ui.theme import layout_width
        room, dots = max(8, layout_width(0) - 10), glyph("ellipsis")      # a pasted line keeps to one row
        return match.group(0) + "\n" + "\n".join(f"  {plat.truncate_ansi(line, room, dots)}" for line in paste_preview(content)) + "\n"
    return PASTE_CHIP_RE.sub(with_preview, shown)


def format_user_prompt_banner(text: str, subagent_label: str | None = "", is_bash: bool = False,
                              max_w: int | None = None, max_rows: int = 0) -> str:
    """Render a submitted prompt as a full-width tinted block (echoed into the transcript), wrapped like it was while it
    was typed. *max_rows*: a longer one ends with how much more there is (a restored message has its pasted text in it)."""
    from axon.ui.theme import layout_width
    tw = max_w or layout_width(0)            # same measure as the turn timeline
    chevron = glyph("chevron")               # ASCII under AXON_ASCII / on a legacy console
    width = max(20, tw - 4)
    lines = text.strip().splitlines() or [""]
    if is_bash:
        first = "! "
        lines[0] = lines[0][1:].lstrip() if lines[0].startswith("!") else lines[0]   # the prefix already shows it
    elif subagent_label:
        first = f"[{subagent_label}] {chevron} "
    else:
        first = f"{chevron} "
    avail = max(8, width - 2 - plat.str_width(first))
    rows = [row for line in lines for row in layout_rows(line, avail, 0)[0]]
    if max_rows and len(rows) > max_rows:
        rows = rows[:max_rows - 1] + [f"{glyph('ellipsis')} +{len(rows) - max_rows + 1} more rows"]
    out = []
    for i, row in enumerate(rows):
        body = highlight_prompt_syntax(row, allow_prefix=(i == 0 and not is_bash)).replace(RST, f"{RST}{GRAY_BG}")
        pad = max(0, avail - plat.str_width(body))
        lead = first if i == 0 else " " * plat.str_width(first)
        out.append(f"  {GRAY_BG}{BOLD}{WHITE} {lead}{RST}{GRAY_BG}{body}{' ' * pad} {RST}")
    return "\n".join(out)


# name, kind ("core": Axon's own, "custom": all others), category, description, takes_args
ALL_SLASH_COMMANDS: list[tuple[str, str, str, str, bool]] = [
    ("/model", "core", "Core & Models", "Switch active LLM (Claude, GPT, DeepSeek)", True),
    ("/keys", "core", "Core & Models", "API keys: add/replace (verified), test, remove, where stored", True),
    ("/endpoint", "core", "Core & Models", "Provider base URLs: redirect to a proxy, add custom endpoints, test, reset", True),
    ("/settings", "core", "Core & Models", "All settings in one place: model, keys, endpoint, permissions, display, cost, data", True),
    ("/provider", "core", "Core & Models", "Connect local or cloud engine (Ollama, LM Studio, OpenRouter, Anthropic, OpenAI)", False),
    ("/env", "core", "Core & Models", "Inspect runtime environment variables and provider keys", False),
    ("/effort", "core", "Core & Models", "Adjust reasoning tier (reflex, balanced, synapse, quantum)", True),
    ("/config", "core", "Core & Models", "View and adjust runtime configuration parameters", True),
    ("/status", "core", "Core & Models", "View live system and agent status", False),
    ("/permissions", "core", "Core & Models", "Inspect permission rules and mode", False),
    ("/add-dir", "core", "Core & Models", "Let tools work in another folder (--save keeps it for this project)", False),
    ("/plan", "core", "Core & Models", "View task checklist or switch to plan mode", True),
    ("/breakdown", "core", "Context & Tokens", "Full input prompt breakdown & token matching", False),
    ("/context", "core", "Context & Tokens", "View context token budget and limits", False),
    ("/compact", "core", "Context & Tokens", "Compact conversation context while preserving key facts", False),
    ("/statusbar", "core", "Context & Tokens", "Live token capacity gauge and metrics", False),
    ("/analytics", "core", "Context & Tokens", "Lifetime workspace analytics and tool insights", False),
    ("/window", "core", "Context & Tokens", "Adjust sliding context window size (e.g. /window 10)", True),
    ("/cost", "core", "Context & Tokens", "Session cost ledger and prompt cache hits", False),
    ("/compare", "core", "Context & Tokens", "Ask 2 to 4 models the same question at once (read-only), with time, tokens and cost", True),
    ("/payload", "core", "Context & Tokens", "Inspect exact prompt payload and tool results", True),
    ("/history", "core", "History & Diff", "View all messages in the conversation", False),
    ("/diff", "core", "History & Diff", "View uncommitted git diff", False),
    ("/review", "core", "History & Diff", "Run automated multi-file code review", True),
    ("/rewind", "core", "History & Diff", "Revert file edits made during previous turns", False),
    ("/copy", "core", "History & Diff", "Copy last response, code blocks, or diff to clipboard", True),
    ("/expand", "core", "History & Diff", "View full un-truncated output or expand any file", True),
    ("/transcript", "core", "History & Diff", "Full-screen transcript: click a tool call to expand it (Ctrl+F)", False),
    ("/export", "core", "History & Diff", "Export session to Markdown, web page, PDF (print) or JSON", True),
    ("/subagents", "core", "Multi-Agent", "Subagent matrix & isolated worker transcripts", False),
    ("/agents", "core", "Multi-Agent", "List and manage custom subagent definitions", True),
    ("/todos", "core", "Multi-Agent", "The task list of this chat (Ctrl+T shows or hides it while Axon works)", False),
    ("/q", "core", "Multi-Agent", "Prompt queue (/q <text>, /q drop <id>, /q clear)", True),
    ("/skills", "core", "Multi-Agent", "Browse skills and create new ones", True),
    ("/mcp", "core", "Multi-Agent", "Model Context Protocol servers and tools", True),
    ("/plugin", "core", "Multi-Agent", "Installed plugins and extension manifests", True),
    ("/hooks", "core", "Multi-Agent", "Lifecycle and tool hooks", True),
    ("/memory", "core", "Multi-Agent", "Manage memory (list, add, delete, view, clear)", True),
    ("/learn", "core", "Multi-Agent", "Teach a new convention to persistent memory", True),
    ("/prompt", "core", "Prompt Engineering", "Optimize rough prompts or load agent templates", True),
    ("/optimize", "core", "Prompt Engineering", "Turn a simple prompt into precise agent instructions", True),
    ("/template", "core", "Prompt Engineering", "Load prompt templates (bugfix, refactor, testgen)", True),
    ("/main", "core", "Sessions & Root", "Switch back to the main agent session", False),
    ("/sessions", "core", "Sessions & Root", "Session switcher dashboard", False),
    ("/rename", "core", "Sessions & Root", "Rename the active session", True),
    ("/tag", "core", "Sessions & Root", "Tag the active session", True),
    ("/star", "core", "Sessions & Root", "Star the active session", False),
    ("/bookmark", "core", "Sessions & Root", "Bookmark the latest reply", True),
    ("/bookmarks", "core", "Sessions & Root", "List, show or remove this chat's bookmarks", True),
    ("/delete", "core", "Sessions & Root", "Delete a past session (/delete <id> or interactive)", True),
    ("/resume", "core", "Sessions & Root", "Resume a previous session", True),
    ("/branch", "core", "Sessions & Root", "Fork the conversation into an independent branch", True),
    ("/find", "core", "Sessions & Root", "Fuzzy file finder (Ctrl+P)", False),
    ("/test", "core", "Sessions & Root", "Run test suite (pytest, npm test, cargo test)", True),
    ("/notify", "core", "Sessions & Root", "Send a test desktop notification", True),
    ("/tools", "core", "Sessions & Root", "List agent tools, schemas and permissions", False),
    ("/doctor", "core", "Sessions & Root", "Local diagnostics & environment health check", False),
    ("/init", "core", "Sessions & Root", "Create an AGENTS.md conventions file in the workspace", False),
    ("/faq", "core", "Session Control", "FAQs & error troubleshooting (/faq 402, 400, pricing)", True),
    ("/btw", "core", "Session Control", "Side question with zero context pollution (/btw <q>)", True),
    ("/voice", "core", "Session Control", "Toggle voice input mode", False),
    ("/kb", "core", "Session Control", "Keybindings and shortcuts cheat sheet", False),
    ("/help", "core", "Session Control", "Categorized command reference", False),
    ("/paste", "core", "Session Control", "Enter multiline paste mode", False),
    ("/thinking", "core", "Session Control", "Toggle reasoning display", True),
    ("/clear", "core", "Session Control", "Clear the conversation and start fresh", False),
    ("/exit", "core", "Session Control", "Save and exit", False),
]

# what a bare "/" lists; every other command is found by typing some of its letters
EVERYDAY_COMMANDS = ("/model", "/provider", "/keys", "/effort", "/resume", "/clear", "/compact", "/rewind", "/context", "/usage",
                     "/memory", "/skills", "/agents", "/tasks", "/mcp", "/permissions", "/changes", "/commit", "/review", "/trace",
                     "/open", "/phone", "/chrome", "/fullscreen", "/config", "/help", "/exit")

_MODE_LABELS = {
    "default": ("manual mode on", SLATE, "⏵"),
    "acceptEdits": ("auto-accept edits on", TEAL, "⏵⏵"),
    "plan": ("plan mode on", PURPLE, "⏸"),
    "dontAsk": ("don't ask on", TEAL, "⏵⏵"),
    "auto": ("auto mode on", TEAL, "⏵⏵"),
    "bypass": ("bypass permissions on", GOLD, "⚠"),
}


def _get_mode_info(mode: str) -> tuple[str, str]:
    label, color, _icon = _MODE_LABELS.get(mode, (f"{mode} mode", SLATE, "⏵"))
    return f"{label} (shift+tab to cycle)", color


def cycle_mode(mode: str, delta: int = 1, locked: tuple[str, ...] = ()) -> str:
    """The next permission mode. ``locked`` modes are skipped (bypass, when a settings file turns it off)."""
    cycle = [m for m in MODES_CYCLE if m not in locked] or MODES_CYCLE[:1]
    if mode not in cycle:
        return cycle[0]
    return cycle[(cycle.index(mode) + delta) % len(cycle)]


def locked_modes() -> tuple[str, ...]:
    """Modes Shift+Tab must not land on: bypass while ``permissions.disableBypassPermissionsMode`` is on,
    since the engine would run it as default while the status line said bypass."""
    perms = getattr(_prompt_agent(), "permissions", None)
    return ("bypass",) if getattr(perms, "bypass_disabled", False) is True else ()


# ─────────────────────────────────────────────────────────────────────────────
# History
# ─────────────────────────────────────────────────────────────────────────────

def history_path() -> Path:
    """Global prompt history (JSONL records {ts, project, session, display})."""
    from axon.storage import user_file
    return user_file("history.jsonl")


def _legacy_history_path() -> Path:
    from axon.storage import user_file
    return user_file("history")


def _read_records(path: Path) -> list[dict[str, Any]]:
    try:
        from axon.storage import read_jsonl
        return read_jsonl(path)
    except ImportError:
        out: list[dict[str, Any]] = []
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(rec, dict):
                        out.append(rec)
        except OSError:
            pass
        return out


_project_of_cache: dict[str, str] = {}


def _project_of(folder: str) -> str:
    """The project root of a folder a history record was written in (old records hold the raw folder)."""
    if folder not in _project_of_cache:
        try:
            from axon.storage import history_project
            root = history_project(Path(folder))
        except ImportError:
            root = Path(folder)
        _project_of_cache[folder] = os.path.normcase(os.path.abspath(root))
    return _project_of_cache[folder]


def _same_project(record_project: str, here: str) -> bool:
    """True when a history record belongs to the project whose root is *here*."""
    return _project_of(record_project) == here


def history_entries(limit: int = HISTORY_LIMIT, cwd: str | None = None, everywhere: bool = False) -> tuple[list[str], dict[str, dict[int, str]]]:
    """One prompt history for the whole project folder, across all of its chats.

    Returns (prompts oldest-first, {prompt: {chip number: stored paste id}}). Records written from the project
    root or any folder below it count; records without a project count everywhere. This session's prompts come
    last, and duplicates collapse to their most recent position. The legacy ~/.axon/history file is still read.
    With *everywhere* the prompts of all projects."""
    try:
        from axon.storage import history_project
        root = history_project(Path(cwd or os.getcwd()))
    except ImportError:
        root = Path(cwd or os.getcwd())
    here = os.path.normcase(os.path.abspath(root))
    entries: list[str] = []
    pastes: dict[str, dict[int, str]] = {}
    for path in (_legacy_history_path(), history_path()):
        for rec in _read_records(path):
            text = str(rec.get("display") or rec.get("text") or "")
            proj = rec.get("project") or rec.get("cwd")
            if not text or (proj and not everywhere and not _same_project(str(proj), here)):
                continue
            entries.append(text)
            stored = rec.get("pastes")
            if isinstance(stored, dict):
                pastes[text] = {int(n): str(paste_id) for n, paste_id in stored.items() if str(n).isdecimal()}
    entries.extend(_SESSION_HISTORY)
    for text, ids in _SESSION_PASTES.items():
        pastes[text] = ids
    seen: set[str] = set()
    out: list[str] = []
    for text in reversed(entries):
        if text not in seen:
            seen.add(text)
            out.append(text)
        if len(out) >= limit:
            break
    out.reverse()
    return out, {text: pastes[text] for text in out if text in pastes}


def load_history(limit: int = HISTORY_LIMIT, cwd: str | None = None) -> list[str]:
    """Just the prompts of :func:`history_entries`."""
    return history_entries(limit, cwd)[0]


def add_history(text: str, session_id: str = "", pastes: dict[int, str] | None = None) -> None:
    """Record a submitted prompt (this module is the only writer of prompt history).

    *text* may contain ``[Pasted text #N +M lines]`` chips; *pastes* holds their full text, which is kept
    once outside the history file so recalling the prompt brings the chips back."""
    text = text.strip()
    if not text:
        return
    try:   # `/keys set openai sk-…` must never reach history.jsonl
        from axon.providers.keystore import redact_command_line
        text = redact_command_line(text)
    except Exception:
        pass
    if text in _CLEARED_DRAFTS:
        _CLEARED_DRAFTS.remove(text)                 # sent after all: an ordinary history entry from now on
        if text in _SESSION_HISTORY:
            _SESSION_HISTORY.remove(text)
    if not _SESSION_HISTORY or _SESSION_HISTORY[-1] != text:
        _SESSION_HISTORY.append(text)
    try:
        from axon.storage import record_history, store_paste
        if pastes:
            _SESSION_PASTES[text] = {n: store_paste(content) for n, content in pastes.items()}
        record_history(Path(os.getcwd()), text, session_id, pastes)
    except ImportError:
        try:
            path = history_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(time.time()), "project": os.getcwd(), "session": session_id,
                                    "display": text}, ensure_ascii=False) + "\n")
        except OSError:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Completion sources
# ─────────────────────────────────────────────────────────────────────────────

_dyn_cache: dict[str, tuple[float, list[tuple[str, str, str, str, bool]]]] = {}


def registered_slash_commands(cwd: Path | None = None) -> list[tuple[str, str, str, str, bool]]:
    """Commands known to the command registry (custom commands, plugin and feature commands, skills,
    MCP prompts) that are not in the static built-in table. Cached for a few seconds."""
    key = str(cwd or os.getcwd())
    hit = _dyn_cache.get(key)
    if hit and time.monotonic() - hit[0] < 5.0:
        return hit[1]
    out: list[tuple[str, str, str, str, bool]] = []
    try:
        from axon.commands.registry import list_command_names, resolve_builtin
        known = {c[0] for c in ALL_SLASH_COMMANDS}
        for name, desc in list_command_names(Path(key)):
            if name not in known:
                known.add(name)
                own = resolve_builtin(name)
                out.append((name, "core" if own else "custom", own.category if own else "Custom & Skills",
                            str(desc or "custom command")[:90], True))
    except Exception:
        out = []
    _dyn_cache[key] = (time.monotonic(), out)
    return out


_NAME_SEP_RE = re.compile(r"[:_-]")


def _squash(name: str) -> str:
    return _NAME_SEP_RE.sub("", name.lower())


def _matches_name(q: str, name: str) -> bool:
    """*q* matches from the start of *name*, or of a word within it, ignoring the separators : _ -."""
    q = _squash(q)
    if not q:
        return False
    low = name.lower()
    if _squash(low).startswith(q):
        return True
    return any(_squash(low[m.end():]).startswith(q) for m in _NAME_SEP_RE.finditer(low))


def name_matches(q: str, name: str, cwd: Path | None = None) -> bool:
    """True when the top row may be highlighted: typing it names this command or one of its aliases, so Enter
    runs it. A typo highlights nothing, and Enter then reports the unknown command."""
    if _matches_name(q, name):
        return True
    try:
        from axon.commands.registry import resolve_builtin
        cmd = resolve_builtin(name)
    except Exception:
        return False
    return cmd is not None and any(_matches_name(q, a) for a in cmd.aliases)


def _everyday(cmds: list[tuple[str, str, str, str, bool]]) -> list[tuple[str, str, str, str, bool]]:
    by_name = {c[0]: c for c in cmds}
    return [by_name[n] for n in EVERYDAY_COMMANDS if n in by_name]


def mid_prompt_matches(query: str, cwd: Path | None = None) -> list[tuple[str, str, str, str, bool]]:
    """Commands for a /word partway through a prompt: only names starting with those letters. A plugin skill also
    matches on its bare name, so /deploy finds myplugin:deploy-app."""
    q = query.lower()
    cmds = ALL_SLASH_COMMANDS + registered_slash_commands(cwd)
    if not q:
        return _everyday(cmds)
    return [c for c in cmds if c[0][1:].lower().startswith(q) or c[0][1:].lower().partition(":")[2].startswith(q)]


def shell_path_matches(token: str, cwd: Path | None = None, limit: int = 50) -> list[str]:
    """Files and directories for a path token in ! mode (directories end in /). The token's spelling is kept."""
    head, _sep, leaf = token.rpartition("/")
    base = os.path.expanduser(head + "/") if head or token.startswith("/") else "./"
    folder = base if os.path.isabs(base) else os.path.join(str(cwd or os.getcwd()), base)
    try:
        names = sorted(os.listdir(folder), key=lambda n: (n.startswith("."), n.lower()))
    except OSError:
        return []
    out: list[str] = []
    for name in names:
        if not name.startswith(leaf) or (name.startswith(".") and not leaf.startswith(".")):
            continue
        out.append(f"{head}/{name}" + ("/" if os.path.isdir(os.path.join(folder, name)) else ""))
        if len(out) >= limit:
            break
    return [o for o in out if o != token]


def match_slash_commands(query: str, cwd: Path | None = None) -> list[tuple[str, str, str, str, bool]]:
    """Commands for the text after '/': exact, prefix, word within a name, name-substring, then description matches.
    A close spelling stays listed when nothing else matches."""
    q = query.lower().lstrip("/")
    cmds = ALL_SLASH_COMMANDS + registered_slash_commands(cwd)
    if not q:
        return _everyday(cmds)
    prefix = sorted((c for c in cmds if c[0][1:].lower().startswith(q)), key=lambda c: c[0][1:].lower() != q)
    words = [c for c in cmds if c not in prefix and _matches_name(q, c[0][1:])]
    aliases = _alias_match(q, cmds)
    sub = [c for c in cmds if c not in prefix and c not in words and q in c[0].lower()]
    desc = [c for c in cmds if c not in prefix and c not in words and c not in sub and q in c[3].lower()]
    found = aliases + prefix + words + sub + desc
    if found:
        return found
    import difflib
    near = difflib.get_close_matches(q, [c[0][1:].lower() for c in cmds], n=5, cutoff=0.6)
    return [c for n in near for c in cmds if c[0][1:].lower() == n]


def _alias_match(q: str, cmds: list[tuple[str, str, str, str, bool]]) -> list[tuple[str, str, str, str, bool]]:
    """Typing an exact alias offers that alias first, so Enter runs the command it names rather than whichever
    command merely mentions the word in its description."""
    if any(c[0][1:].lower() == q for c in cmds):
        return []
    try:
        from axon.commands.registry import resolve_builtin
        cmd = resolve_builtin(q)
    except Exception:
        return []
    if cmd is None or (q not in cmd.aliases and not cmd.hidden):      # a hidden command shows once typed in full
        return []
    return [(f"/{q}", "builtin", "Aliases", str(cmd.description or "")[:90], True)]


_res_cache: dict[str, Any] = {"t": 0.0, "items": []}


def mcp_resource_mentions(ttl: float = 10.0) -> list[str]:
    """'server:uri' strings for resources of connected MCP servers (never starts a server)."""
    now = time.monotonic()
    if now - _res_cache["t"] < ttl:
        return list(_res_cache["items"])
    items: list[str] = []
    try:
        from axon.mcp import bridge as _bridge_mod
        bridge = getattr(_bridge_mod, "_bridge", None)
        conns = dict(getattr(bridge, "connections", {}) or {}) if bridge is not None else {}
        for name, conn in sorted(conns.items()):
            client = getattr(conn, "client", None)
            if not getattr(conn, "connected", False) or client is None:
                continue
            try:
                if hasattr(client, "has") and not client.has("resources"):
                    continue
                for res in client.list_resources(refresh=False)[:200]:
                    uri = str(res.get("uri") or "") if isinstance(res, dict) else ""
                    if uri and not _bridge_mod.is_ui_resource(res):  # MCP Apps pages are not content
                        items.append(f"{name}:{uri}")
            except Exception:
                continue
    except Exception:
        items = []
    _res_cache.update(t=now, items=items)
    return items


def is_resource_mention(item: str) -> bool:
    return item in _res_cache["items"]


def workspace_dirs(files: list[str]) -> list[str]:
    """Every parent directory of the given relative paths, as 'dir/' (shallow first)."""
    seen: set[str] = set()
    for f in files:
        parts = f.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            seen.add("/".join(parts[:i]) + "/")
    return sorted(seen, key=lambda d: (d.count("/"), d))


def match_files(query: str, cwd: Path | None = None, limit: int = 50) -> list[str]:
    """@-completion candidates: files and directories ('dir/'), plus 'server:uri' MCP resources."""
    from axon.ui.fuzzy_picker import list_workspace_files, rank_files
    resources = mcp_resource_mentions()
    server = query.split(":", 1)[0] if ":" in query else ""
    if server and any(r.startswith(server + ":") for r in resources):
        return rank_files(query, resources, limit=limit)
    files = list_workspace_files(Path(cwd or os.getcwd()))
    if query.endswith("/"):
        under = [f for f in workspace_dirs(files) + files if f.startswith(query) and f != query]
        children = [f for f in under if "/" not in f[len(query):].rstrip("/")]
        if children:
            return children[:limit]
    ranked = rank_files(query, files + workspace_dirs(files), limit=limit)
    if resources:
        extra = rank_files(query, resources, limit=10) if query else resources[:5]
        ranked = ranked[:max(0, limit - len(extra))] + [r for r in extra if r not in ranked]
    return ranked


EXPAND_INLINE_CHARS = 20_000       # a chip larger than this is edited in $EDITOR instead of expanded in the prompt


from axon.agent.large_input import expand_for_send, paste_notice  # noqa: E402,F401  (plain functions, shared with the web app)


def _prompt_limit(agent: Any) -> int | None:
    """Tokens one message may use before it is spilled, from the attached agent's model and settings."""
    try:
        from axon.agent import large_input
        window = agent.context.context_window(agent.settings.model)
        return large_input.inline_limit(window, int(getattr(agent.settings, "large_input_tokens", 0) or 0))
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Editor state (pure logic; rendering and I/O are separate so it is testable)
# ─────────────────────────────────────────────────────────────────────────────

_SLASH_RE = re.compile(r"(?:^|\s)/([\w:.-]*)$")
_AT_RE = re.compile(r"(?:^|\s)@([^\s]*)$")
PASTE_MERGE_SECONDS = 1.0  # pieces of one paste arrive back to back
PASTE_CHIP_RE = re.compile(r"\[Pasted text #(\d+)(?: \+\d+ lines)?\]")
CHIP_RE = re.compile(r"\[(?:Image #\d+|File #\d+: [^\]\n]*|Pasted text #\d+(?: \+\d+ lines)?)\]")      # one thing: coloured and deleted whole
LARGE_PASTE_CHARS = 1200
LARGE_PASTE_LINES = 12


def _no_spaces_script(ch: str) -> bool:
    """Chinese, Japanese, Korean, Thai and similar text is written without spaces; each character counts as a word."""
    return "\u0e00" <= ch <= "\u0eff" or "\u1000" <= ch <= "\u109f" or "\u1780" <= ch <= "\u17ff" \
        or "\u3040" <= ch <= "\u30ff" or "\u3400" <= ch <= "\u9fff" or "\uac00" <= ch <= "\ud7af" or "\uf900" <= ch <= "\ufaff"


@dataclass
class Popup:
    kind: str                  # "slash" | "file" | "emoji" | "path"
    items: list[Any]
    query: str
    start: int                 # buffer index where the completed token starts
    index: int = 0
    highlighted: bool = True   # False: Enter sends the text as typed (no name matched; or a mid-prompt list)


def _char_start(text: str, pos: int) -> int:
    """Where the character that ends at *pos* begins: a flag, a skin tone or a joined emoji is one character on screen."""
    i = pos - 1
    if "\U0001f1e6" <= text[i] <= "\U0001f1ff":            # flags are pairs of these letters
        n = 1
        while n <= i and "\U0001f1e6" <= text[i - n] <= "\U0001f1ff":
            n += 1
        return i - 1 if n % 2 == 0 else i
    while i > 0 and ("\U0001f3fb" <= text[i] <= "\U0001f3ff" or text[i] in "\ufe0f\u20e3\u200d"
                     or (text[i - 1] == "\u200d" and ord(text[i]) >= 0x2190)):
        i -= 1
    return i


@dataclass
class EditorState:
    mode: str = "default"
    buf: str = ""
    pos: int = 0
    history: list[str] = field(default_factory=list)
    hist_idx: int = -1         # -1 = editing a fresh line
    hist_prefix: str = ""
    draft: str = ""
    draft_pastes: dict[int, str] = field(default_factory=dict)       # the draft's chips while browsing history
    history_pastes: dict[str, dict[int, str]] = field(default_factory=dict)   # prompt -> {chip number: paste id}
    undo: list[tuple[str, int]] = field(default_factory=list)
    dismissed: bool = False    # popup closed with Esc until the buffer changes
    popup_index: int = 0
    popup_moved: bool = False  # the user picked a row with the arrows, so Enter takes that row
    mid_list_open: bool = False  # Tab opened the list of commands for a /word partway through the prompt
    text_width: int = 0        # cells per row of the prompt text, as last laid out (0: not drawn yet)
    text_at: tuple[int, int, int, int] = (0, 0, 0, 0)     # where the text was drawn: rows, first of them, column, hidden '!'
    marked: tuple[int, int] | None = None                 # text selected with the mouse: from, up to (indexes of buf)
    clicks: tuple[float, int, int] = (0.0, -1, 0)         # the last click on the text: when, where, how many in a row
    popup_at: tuple[int, int, int] = (0, 0, 0)            # where the completion list was drawn: row, rows, first item
    emoji_enabled: bool = True
    spell: Any = None          # axon.ui.spellcheck.SpellChecker when spell checking is on
    last_esc: float = 0.0
    last_ctrl_d: float = 0.0
    notice: str = ""
    cwd: Path = field(default_factory=Path.cwd)
    kill_ring: list[str] = field(default_factory=list)
    yank_span: tuple[int, int] | None = None
    yank_idx: int = 0
    pastes: dict[int, str] = field(default_factory=dict)
    search: str | None = None  # Ctrl+R query while searching
    effort: str = ""           # set by the effort keys: what the status line shows until the next prompt
    search_saved: tuple[str, int, dict[int, str]] = ("", 0, {})
    search_hits: list[str] = field(default_factory=list)       # Ctrl+R: the prompts that match, the newest first
    search_at: int = -1                                        # which of them is in the box
    search_everywhere: bool = False
    _search_pool: tuple[list[str], dict[str, dict[int, str]]] = field(default_factory=lambda: ([], {}))
    _loaded_pastes: dict[str, str | None] = field(default_factory=dict)
    vim: Any = None            # axon.ui.vim.VimState when vim mode is on
    status_rows: list[str] = field(default_factory=list)  # custom / built-in status line
    ghost: str = ""            # suggested next prompt shown dim in the empty bar (never part of the buffer)
    window_tokens: int = 200_000     # the model's context window, for the paste-size notice
    large_input_setting: int = 0     # settings.large_input_tokens

    # -- editing primitives -------------------------------------------------------------------
    def _snapshot(self) -> None:
        if not self.undo or self.undo[-1] != (self.buf, self.pos):
            self.undo.append((self.buf, self.pos))
            del self.undo[:-200]

    def _changed(self) -> None:
        self.dismissed = False
        self.popup_index = 0
        self.popup_moved = False
        self.hist_idx = -1
        self.yank_span = None

    def insert(self, text: str) -> None:
        if not text:
            return
        self._snapshot()
        self.buf = self.buf[:self.pos] + text + self.buf[self.pos:]
        self.pos += len(text)
        self._changed()
        if text == ":" and self.emoji_enabled and not self.buf.startswith("!"):
            from axon.ui.emoji import replace_complete
            hit = replace_complete(self.buf[:self.pos])
            if hit is not None:
                self.buf = self.buf[:hit[0]] + hit[1] + self.buf[self.pos:]
                self.pos = hit[0] + len(hit[1])

    def insert_paste(self, text: str) -> None:
        """Insert pasted text; very large pastes collapse into a [Pasted text #N] chip.

        A paste that arrives right after the previous one, with the cursor still at the end of its chip,
        is the same paste split by the terminal: it is merged into that chip instead of starting a new one."""
        if self._merge_into_last_chip(text):
            return
        if self._insert_drop(text):
            return
        if CHIP_RE.fullmatch(text):              # a picture's path that became its chip: a space like after any dropped file
            text += " "
        lines = text.count("\n") + 1
        if len(text) >= LARGE_PASTE_CHARS or lines > LARGE_PASTE_LINES:
            n = max(self.pastes, default=0) + 1
            self.pastes[n] = text
            _save_paste(text)
            self.insert(f"[Pasted text #{n} +{lines} lines]")
            self._last_chip = (n, time.monotonic())
            self.notice = paste_notice(text, self.window_tokens, self.large_input_setting)
        else:
            self.insert(text)

    def _insert_drop(self, text: str) -> bool:
        """A paste that is nothing but existing file paths is a drag and drop: save the files now, since they
        may be temporary, and show chips in the prompt."""
        try:
            from axon.agent.attachments import ingest_drop
            dropped = ingest_drop(text)
        except Exception:
            return False
        if dropped is None:
            return False
        chips, notice = dropped
        if chips:
            self.insert(chips + " ")
        if notice:
            self.notice = notice
        return True

    def _merge_into_last_chip(self, text: str) -> bool:
        last = getattr(self, "_last_chip", None)
        if not last or time.monotonic() - last[1] > PASTE_MERGE_SECONDS:
            return False
        n = last[0]
        chip = self._chip_text(n)
        if not chip or not self.buf[:self.pos].endswith(chip):
            return False
        previous = self.pastes[n]
        merged = previous + text
        self.pastes[n] = merged
        _save_paste(merged, replaces=previous)
        new_chip = f"[Pasted text #{n} +{merged.count(chr(10)) + 1} lines]"
        start = self.pos - len(chip)
        self.buf = self.buf[:start] + new_chip + self.buf[self.pos:]
        self.pos = start + len(new_chip)
        self._last_chip = (n, time.monotonic())
        return True

    def _chip_text(self, n: int) -> str:
        text = self.pastes.get(n)
        return f"[Pasted text #{n} +{text.count(chr(10)) + 1} lines]" if text is not None else ""

    def expanded(self) -> str:
        """Buffer with paste chips replaced by their full content (what gets submitted)."""
        return PASTE_CHIP_RE.sub(lambda m: self.pastes.get(int(m.group(1)), m.group(0)), self.buf)

    def chip_at_cursor(self) -> "re.Match[str] | None":
        """The paste chip the cursor is in, at the end of, or at the start of, else the only chip in the prompt."""
        found = [m for m in PASTE_CHIP_RE.finditer(self.buf) if int(m.group(1)) in self.pastes]
        for m in found:
            if m.start() <= self.pos <= m.end():
                return m
        return found[0] if len(found) == 1 else None

    def expand_chip(self, m: "re.Match[str]") -> None:
        self._snapshot()
        text = self.pastes[int(m.group(1))]
        self.buf = self.buf[:m.start()] + text + self.buf[m.end():]
        self.pos = m.start() + len(text)
        self._changed()

    def backspace(self) -> None:
        if self.pos > 0:
            self._snapshot()
            # Delete a whole chip at once.
            m = None
            for m in CHIP_RE.finditer(self.buf):
                if m.end() == self.pos:
                    break
            else:
                m = None
            start = m.start() if m else _char_start(self.buf, self.pos)
            self.buf = self.buf[:start] + self.buf[self.pos:]
            self.pos = start
            self._changed()

    def delete(self) -> None:
        if self.pos < len(self.buf):
            self._snapshot()
            # A chip starting at the cursor goes as a whole (like backspace at its end).
            m = CHIP_RE.match(self.buf, self.pos)
            self.buf = self.buf[:self.pos] + self.buf[(m.end() if m else self.pos + 1):]
            self._changed()

    def set_text(self, text: str, pos: int | None = None) -> None:
        self.buf = text
        self.pos = len(text) if pos is None else max(0, min(pos, len(text)))

    def clear(self) -> None:
        if self.buf:
            self._snapshot()
            self.draft = ""
            if self.buf.strip() and (not self.history or self.history[-1] != self.buf):
                self.history.append(self.buf)  # Up restores the cleared draft
                self._remember_chips(self.buf)
                remember_cleared_draft(self.buf, self.pastes)
        self.set_text("")
        self._changed()

    def word_left(self) -> int:
        """Start of the previous word: a word is a run of letters and digits, so _ . / separate words."""
        i = self.pos
        while i > 0 and not self.buf[i - 1].isalnum():
            i -= 1
        if i > 0 and _no_spaces_script(self.buf[i - 1]):
            return i - 1
        while i > 0 and self.buf[i - 1].isalnum() and not _no_spaces_script(self.buf[i - 1]):
            i -= 1
        return i

    def word_right(self) -> int:
        """End of the current word, or of the next one when the cursor is between words."""
        i, n = self.pos, len(self.buf)
        while i < n and not self.buf[i].isalnum():
            i += 1
        if i < n and _no_spaces_script(self.buf[i]):
            return i + 1
        while i < n and self.buf[i].isalnum() and not _no_spaces_script(self.buf[i]):
            i += 1
        return i

    def space_left(self) -> int:
        """Back to the previous whitespace (Ctrl+W): one press removes a whole path or --flag=value."""
        i = self.pos
        while i > 0 and self.buf[i - 1].isspace():
            i -= 1
        while i > 0 and not self.buf[i - 1].isspace():
            i -= 1
        return i

    def kill(self, start: int, end: int) -> None:
        if start < end:
            self._snapshot()
            self.kill_ring.append(self.buf[start:end])
            del self.kill_ring[:-20]
            self.buf = self.buf[:start] + self.buf[end:]
            self.pos = start
            self._changed()

    def yank(self, cycle: bool = False) -> None:
        """Ctrl+Y pastes the last kill; Alt+Y right after replaces it with older kills."""
        if not self.kill_ring:
            return
        if cycle and self.yank_span is not None:
            start, end = self.yank_span
            self.yank_idx = (self.yank_idx + 1) % len(self.kill_ring)
            text = self.kill_ring[-1 - self.yank_idx]
            self.buf = self.buf[:start] + text + self.buf[end:]
            self.pos = start + len(text)
            self.yank_span = (start, self.pos)
            return
        if cycle:
            return
        self.yank_idx = 0
        text = self.kill_ring[-1]
        start = self.pos
        self.insert(text)
        self.yank_span = (start, self.pos)

    def line_bounds(self) -> tuple[int, int]:
        start = self.buf.rfind("\n", 0, self.pos) + 1
        end = self.buf.find("\n", self.pos)
        return start, (len(self.buf) if end == -1 else end)

    def undo_last(self) -> None:
        if self.undo:
            self.buf, self.pos = self.undo.pop()
            self.dismissed = False

    # -- multi-line cursor movement -----------------------------------------------------------
    def move_vertical(self, delta: int) -> bool:
        """Move the cursor one logical line up/down keeping the column. False at the edge."""
        start, _end = self.line_bounds()
        col = self.pos - start
        if delta < 0:
            if start == 0:
                return False
            prev_start = self.buf.rfind("\n", 0, start - 1) + 1
            self.pos = min(prev_start + col, start - 1)
        else:
            nxt = self.buf.find("\n", self.pos)
            if nxt == -1:
                return False
            nxt_end = self.buf.find("\n", nxt + 1)
            nxt_end = len(self.buf) if nxt_end == -1 else nxt_end
            self.pos = min(nxt + 1 + col, nxt_end)
        return True

    def move_visual(self, delta: int) -> bool:
        """Move one row as drawn, wrapped or multiline, keeping the column. False on the first / last row."""
        if self.text_width <= 0:
            return self.move_vertical(delta)
        base = 1 if self.buf.startswith("!") else 0
        body = self.buf[base:]
        cells = visual_cells(body, self.text_width)
        row, col = cells[max(0, self.pos - base)]
        target = row + delta
        if target < 0 or target > cells[-1][0]:
            return False
        same = [i for i, c in enumerate(cells) if c[0] == target]
        self.pos = base + min(same, key=lambda i: (abs(cells[i][1] - col), i))
        return True

    # -- history ------------------------------------------------------------------------------
    def history_step(self, delta: int) -> bool:
        """Navigate history (delta -1 = older). Filters by the text typed before navigating."""
        if self.hist_idx == -1:
            self.hist_prefix = self.buf if "\n" not in self.buf else ""
            self.draft = self.buf
            self.draft_pastes = dict(self.pastes)
        matches = self._history_matches()
        if not matches:
            return False
        if self.hist_idx == -1:
            if delta > 0:
                return False
            target = matches[-1]
        else:
            cur = matches.index(self.hist_idx) if self.hist_idx in matches else len(matches)
            nxt = cur + delta
            if nxt >= len(matches):
                self.hist_idx = -1
                self.set_text(self.draft)
                self.pastes = dict(self.draft_pastes)
                return True
            if nxt < 0:
                return False
            target = matches[nxt]
        self.hist_idx = target
        self.set_text(self.history[target])
        self.pastes = self._recalled_pastes(self.history[target])
        self.dismissed = True
        return True

    def _history_matches(self) -> list[int]:
        return [i for i, h in enumerate(self.history) if h.startswith(self.hist_prefix) and h != self.draft]

    def history_position(self) -> tuple[int, int] | None:
        """(n, total) while browsing history, counted oldest = 1 across every chat of the project; else None."""
        if self.hist_idx == -1:
            return None
        matches = self._history_matches()
        if self.hist_idx not in matches:
            return None
        return matches.index(self.hist_idx) + 1, len(matches)

    def _recalled_pastes(self, entry: str) -> dict[int, str]:
        """The full text behind the chips of a recalled prompt (empty for prompts stored without chips)."""
        try:
            from axon.storage import load_paste
        except ImportError:
            return {}
        ids = self.history_pastes.get(entry) or (self._search_pool[1].get(entry) if self.search is not None else None) or {}
        for paste_id in ids.values():
            if paste_id not in self._loaded_pastes:
                self._loaded_pastes[paste_id] = load_paste(paste_id)
        found = {n: self._loaded_pastes[paste_id] for n, paste_id in ids.items()}
        return {n: text for n, text in found.items() if text is not None}

    def _remember_chips(self, entry: str) -> None:
        used = {int(m.group(1)): self.pastes[int(m.group(1))] for m in PASTE_CHIP_RE.finditer(entry)
                if int(m.group(1)) in self.pastes}
        if not used:
            return
        try:
            from axon.storage import store_paste
            self.history_pastes[entry] = {n: store_paste(text) for n, text in used.items()}
        except ImportError:
            pass

    def search_start(self) -> None:
        self.search = ""
        self.search_everywhere = False
        self.search_saved = (self.buf, self.pos, dict(self.pastes))
        self._search_pool = (self.history, self.history_pastes)
        self.search_hits, self.search_at = self._search_matches(), -1

    def _search_matches(self) -> list[str]:
        """Earlier prompts with the query in them or in the text pasted into them, the newest first."""
        q = (self.search or "").lower()
        history, pastes = self._search_pool
        return [h for h in reversed(history)
                if q in h.lower() or (h in pastes and any(q in text.lower() for text in self._recalled_pastes(h).values()))]

    def search_update(self, step: int = 0) -> None:
        """Go to the newest match of what is typed, or with *step* to the next older (1) or newer (-1) one."""
        if step:
            if 0 <= self.search_at + step < len(self.search_hits):
                self.search_at += step
        else:
            self.search_hits = self._search_matches()
            self.search_at = 0 if self.search_hits and self.search else -1
        if self.search_at >= 0:
            self.set_text(self.search_hits[self.search_at])
            self.pastes = self._recalled_pastes(self.buf)
        else:
            self._search_restore()

    def search_scope(self) -> None:
        """Search the prompts of every project, or only of this one again."""
        self.search_everywhere = not self.search_everywhere
        self._search_pool = history_entries(everywhere=True) if self.search_everywhere else (self.history, self.history_pastes)
        self.search_update()

    def _search_restore(self) -> None:
        self.set_text(self.search_saved[0], self.search_saved[1])
        self.pastes = dict(self.search_saved[2])

    def search_end(self, accept: bool) -> None:
        if not accept:
            self._search_restore()
        self.search = None
        self.dismissed = True

    def shell_history_complete(self) -> bool:
        """Tab in ! mode: complete from earlier shell commands in this project's history."""
        prefix = self.buf
        for h in reversed(self.history):
            if h.startswith("!") and h.startswith(prefix) and h != prefix:
                self._snapshot()
                self.set_text(h)
                return True
        return False

    # -- completion ---------------------------------------------------------------------------
    def click(self, row: int, col: int) -> str:
        """A click on that place of the drawn prompt: on the text the cursor goes there, on a completion the key that
        fills it in comes back."""
        at, listed, top = self.popup_at
        self.marked = None
        if 1 <= row <= self.text_at[0]:
            self.pos = self._index_at(row, col)
            now, (when, where, count) = time.monotonic(), self.clicks
            count = count + 1 if now - when < 0.4 and abs(where - self.pos) <= 1 else 1
            self.clicks = (now, self.pos, count)
            if count > 1:                     # twice: the word, three times: the line
                spans = (m.span() for m in re.finditer(r"[^\n]+" if count > 2 else r"[\w./~@:+-]+|[^\w\s]", self.buf))
                self._mark(*next(((a, b) for a, b in spans if a <= self.pos < b or count > 2 and self.pos == b), (0, 0)))
                self.copy_marked()
        elif at <= row < at + listed:
            self.popup_index, self.popup_moved = top + row - at, True
            return "tab"
        return ""

    def _index_at(self, row: int, col: int) -> int:
        """The place in the text that is drawn there; past an edge, the nearest one."""
        rows, first, left, hidden = self.text_at
        cells = visual_cells(self.buf[hidden:], self.text_width)
        line = [n for n, (r, _c) in enumerate(cells) if r == first + max(1, min(row, rows)) - 1]
        return hidden + max((n for n in line if cells[n][1] <= col - left), default=line[0] if line else 0)

    def _mark(self, a: int, b: int) -> None:
        """Select from *a* up to *b*; a chip is taken as a whole."""
        for m in CHIP_RE.finditer(self.buf):
            if m.start() < b and a < m.end():
                a, b = min(a, m.start()), max(b, m.end())
        self.marked = (a, b) if a < b else None
        if self.marked:
            self.pos = b

    def drag(self, key: str) -> None:
        """The mouse went over the prompt with the button down (platform.SELECT_PREFIX)."""
        r1, c1, r2, c2, done = map(int, key.split(":")[1:])
        if self.search is not None or not 1 <= r1 <= self.text_at[0]:
            return
        a, b = sorted((self._index_at(r1, c1), self._index_at(r2, c2)))
        self._mark(a, min(len(self.buf), b + 1))
        if done:
            self.copy_marked()

    def copy_marked(self) -> None:
        if self.marked is None:
            return
        text = self.buf[slice(*self.marked)]
        from axon.ui import fullscreen
        screen = fullscreen.active()
        if screen is not None:
            screen.copy(text)
            return
        from axon.ui.clipboard import copy_to_clipboard
        if copy_to_clipboard(text):
            self.notice = f"Copied {len(text):,} character{'s' if len(text) != 1 else ''}"

    def _drop_marked(self, span: tuple[int, int]) -> None:
        self._snapshot()
        self.buf, self.pos = self.buf[:span[0]] + self.buf[span[1]:], span[0]
        self._changed()

    def popup(self) -> Popup | None:
        if self.dismissed or self.search is not None:
            return None
        before = self.buf[:self.pos]
        if self.buf.startswith("!"):
            return self._shell_path_popup(before)
        m = _SLASH_RE.search(before)
        if m and m.start(1) == 1 and not before[:m.start(1) - 1].strip():      # the message starts with this command
            items = match_slash_commands(m.group(1), self.cwd)
            if items:
                lit = self.popup_moved or not m.group(1) or name_matches(m.group(1), items[0][0][1:], self.cwd)
                return Popup("slash", items, m.group(1), m.start(1) - 1, self.popup_index % len(items), lit)
            return None
        if m and "/" not in m.group(1):                   # partway through a prompt: a list only after Tab
            if not self.mid_list_open:
                return None
            items = mid_prompt_matches(m.group(1), self.cwd)
            if items:
                return Popup("slash", items, m.group(1), m.start(1) - 1, self.popup_index % len(items))
            self.mid_list_open = False
            return None
        self.mid_list_open = False
        if self.emoji_enabled:
            from axon.ui.emoji import suggestions
            found = suggestions(before)
            if found is not None:
                return Popup("emoji", found[1], before[found[0]:], found[0], self.popup_index % len(found[1]))
        m = _AT_RE.search(before)
        if m:
            items = match_files(m.group(1), self.cwd)
            if items:
                return Popup("file", items, m.group(1), self.pos - len(m.group(1)) - 1, self.popup_index % len(items))
        return None

    def _shell_path_popup(self, before: str) -> Popup | None:
        """In ! mode a token containing a forward slash lists matching files and directories."""
        m = re.search(r"(?:^!\s*|\s)([^\s]*/[^\s]*)$", before)
        if m is None:
            return None
        items = shell_path_matches(m.group(1), self.cwd)
        return Popup("path", items, m.group(1), m.start(1), self.popup_index % len(items)) if items else None

    def mid_prompt_ghost(self) -> tuple[str, int]:
        """(rest of the top match, how many more match) for a /word partway through the prompt."""
        if self.dismissed or self.mid_list_open or self.search is not None or self.buf.startswith("!") or self.pos != len(self.buf):
            return "", 0
        m = _SLASH_RE.search(self.buf)
        if m is None or m.start(1) == 1 or not m.group(1) or "/" in m.group(1):
            return "", 0
        items = mid_prompt_matches(m.group(1), self.cwd)
        if not items:
            return "", 0
        name = items[0][0][1:]
        q = m.group(1).lower()
        low = name.lower()
        rest = name[len(q):] if low.startswith(q) else name[low.rfind(":" + q) + 1 + len(q):]
        return rest, len(items) - 1

    def accept_completion(self, pop: Popup, for_submit: bool = False) -> bool:
        """Insert the selected completion. Returns True when the buffer should be submitted."""
        self.popup_moved = False
        self.mid_list_open = False
        if pop.kind == "emoji":
            self._snapshot()
            glyph_text = pop.items[pop.index][1]
            self.set_text(self.buf[:pop.start] + glyph_text + self.buf[self.pos:], pop.start + len(glyph_text))
            self.dismissed = False
            self.popup_index = 0
            return False
        if pop.kind == "path":
            path = pop.items[pop.index]
            self._snapshot()
            new = self.buf[:pop.start] + path + ("" if path.endswith("/") else " ")
            self.set_text(new + self.buf[self.pos:], len(new))
            self.dismissed = not path.endswith("/")
            self.popup_index = 0
            return False
        if pop.kind == "slash":
            name, _kind, _cat, _desc, takes_args = pop.items[pop.index]
            rest = self.buf[self.pos:]
            head = self.buf[:pop.start]
            if for_submit and not head.strip():
                self.set_text(name + rest)
                return True
            fill = head + name + (" " if takes_args or rest or head.strip() else "")
            self._snapshot()
            self.set_text(fill + rest.lstrip(), len(fill))
            self.dismissed = True
            return False
        path = pop.items[pop.index]
        drill = path.endswith("/") and not for_submit and not is_resource_mention(path)
        if " " in path:
            path = f'"{path}"'
        self._snapshot()
        new = self.buf[:pop.start] + "@" + path + ("" if drill else " ")
        self.set_text(new + self.buf[self.pos:].lstrip(" "), len(new))
        self.dismissed = not drill   # Tab on a directory keeps the popup open on its contents
        return False


def _paste_file_name(text: str) -> str:
    import hashlib
    return f"{hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:16]}.txt"


def _save_paste(text: str, replaces: str | None = None) -> None:
    """Keep large pastes in the active session's folder (sessions/<id>/pastes) so it can be inspected later.
    *replaces* is the earlier part of a paste the terminal split, whose copy this one supersedes."""
    try:
        from axon.storage import active_session_subdir
        d = active_session_subdir("pastes")
        (d / _paste_file_name(text)).write_text(text, encoding="utf-8")
        if replaces is not None:
            (d / _paste_file_name(replaces)).unlink(missing_ok=True)
    except OSError:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────────────

def _soft_breaks(text: str, width: int) -> set[int]:
    """Indexes in *text* where a new row starts because the row before is full: after the last space when there is one
    in the second half of the row, else in the middle of the word."""
    breaks: set[int] = set()
    start, col, space = 0, 0, -1               # first index of the row, its width so far, index after its last space
    cols: list[int] = []                       # column of each character on its row
    for i, ch in enumerate(text):
        w = 0 if ch == "\n" else (4 if ch == "\t" else plat.char_width(ch))
        if ch != "\n" and col + w > width:
            at = space if space > start and cols[space - 1] >= width // 2 else i
            breaks.add(at)
            col = sum(4 if c == "\t" else plat.char_width(c) for c in text[at:i])
            start, space = at, -1
        cols.append(col)
        if ch == "\n":
            start, col, space = i + 1, 0, -1
        else:
            col += w
            if ch == " ":
                space = i + 1
    return breaks


def visual_cells(text: str, width: int) -> list[tuple[int, int]]:
    """(row, column) of every cursor position in *text* soft-wrapped like :func:`layout_rows`."""
    width = max(4, width)
    out: list[tuple[int, int]] = []
    row, col = 0, 0
    breaks = _soft_breaks(text, width)
    for i, ch in enumerate(text):
        w = 0 if ch == "\n" else (4 if ch == "\t" else plat.char_width(ch))
        if i in breaks:
            row, col = row + 1, 0
        out.append((row, col))
        if ch == "\n":
            row, col = row + 1, 0
        else:
            col += w
    out.append((row + 1, 0) if col >= width else (row, col))
    return out


def layout_rows(text: str, width: int, pos: int) -> tuple[list[str], int, int]:
    """Soft-wrap text into rows of at most `width` cells. Returns (rows, cursor_row, cursor_col)."""
    width = max(4, width)
    rows: list[str] = [""]
    row_w = 0
    cur_row, cur_col = 0, 0
    breaks = _soft_breaks(text, width)
    for i, ch in enumerate(text):
        if i == pos:
            cur_row, cur_col = len(rows) - 1, row_w
        if ch == "\n":
            rows.append("")
            row_w = 0
            continue
        w = plat.char_width(ch) if ch != "\t" else 4
        if i in breaks:
            rows.append("")
            row_w = 0
            if i == pos:
                cur_row, cur_col = len(rows) - 1, 0
        rows[-1] += ch if ch != "\t" else "    "
        row_w += w
    if pos >= len(text):
        cur_row, cur_col = len(rows) - 1, row_w
        if cur_col >= width:
            rows.append("")
            cur_row, cur_col = len(rows) - 1, 0
    return rows, cur_row, cur_col


@dataclass
class PromptChrome:
    effort: str = "high"
    plan_summary: str | None = None
    queue_summary: str | None = None
    subagent_label: str | None = None
    hide_vim: bool = False     # statusLine.hideVimModeIndicator: the user's script shows vim.mode itself
    hint: str = ""             # what the empty prompt says, when it is not waiting for the next question
    title: str = ""            # on the rule above the prompt: who reads what is typed, when it is not the main conversation
    notice: str = ""           # said for a moment in place of the mode (what the editor itself says: EditorState.notice)
    background: int = 0        # how many tasks run in the background
    work_rows: list[str] = field(default_factory=list)      # the conversations and tasks (work_list.py) ...
    work_at: int = -1          # ... and the row of the prompt where they were drawn (-1: not drawn)


def status_line(mode: str, chrome: PromptChrome, width: int, vim_label: str = "") -> str:
    label, color, icon = _MODE_LABELS.get(mode, (f"{mode} mode", SLATE, "⏵"))
    left = f"{color}{BOLD}{icon} {label}{RST} {DARK_SLATE}(shift+tab to cycle){RST}"
    if vim_label:
        vim_color = MINT if "INSERT" in vim_label else GOLD
        left = f"{vim_color}{BOLD}{vim_label}{RST}  " + left
    if chrome.background:
        left += f" {DARK_SLATE}{glyph('dot')}{RST} {TEAL}{chrome.background} background task{'s' if chrome.background != 1 else ''}{RST}"
    badges = []
    if chrome.plan_summary:
        badges.append(f"{MINT}{chrome.plan_summary}{RST}")
    if chrome.queue_summary:
        badges.append(f"{CYAN}{chrome.queue_summary}{RST}")
    if chrome.subagent_label:
        badges.append(f"{CYAN}{chrome.subagent_label}{RST} {DARK_SLATE}/main to return{RST}")
    if badges:
        left += "  " + "  ".join(badges)
    right = f"{SLATE}○ {chrome.effort}{RST}"
    gap = width - plat.str_width(left) - plat.str_width(right)
    return f"  {left}{' ' * gap}{right}" if gap >= 2 else f"  {left}"


def _search_rows(st: EditorState, cols: int, max_rows: int) -> list[str]:
    """Ctrl+R: the search line, the matches with the current one marked, and the keys."""
    from axon.ui.picker import fold_hint
    hits, at = st.search_hits, st.search_at
    where = "all projects" if st.search_everywhere else "this project"
    count = f"{max(at, 0) + 1} of {len(hits)}" if hits else f"{ROSE}no match{RST}"
    out = [f"  {GOLD}Search earlier prompts:{RST} {WHITE}{st.search}{RST}{CYAN}▏{RST}  {DARK_SLATE}{count}{DARK_SLATE} · {where}{RST}"]
    first = max(0, min(at - max_rows // 2, len(hits) - max_rows))
    q = (st.search or "").lower()
    for i, hit in enumerate(hits[first:first + max_rows], first):
        text = " ".join(hit.split())
        if q and q not in text.lower():                   # the match is inside pasted text: show that place
            pasted = next((t for t in st._recalled_pastes(hit).values() if q in t.lower()), "")
            spot = max(0, pasted.lower().find(q) - 20)
            text += f" · {' '.join(pasted[spot:spot + 80].split())}"
        elif q and text.lower().find(q) > cols - 20:      # far into a long prompt
            text = "…" + text[text.lower().find(q) - 20:]
        mark, color = (f"{MINT}{BOLD}❯{RST}", BOLD + WHITE) if i == at else (" ", SLATE)
        out.append(safe_ansi_truncate(f"  {mark} {color}{plat.truncate_ansi(text, cols - 6)}{RST}", cols - 1))
    other = "this project only" if st.search_everywhere else "all projects"
    return out + [f"  {DARK_SLATE}{row}{RST}" for row in
                  fold_hint(f"↑↓ move · enter run · tab edit · ctrl+a {other} · ctrl+c cancel", cols - 4)]


def render_popup(pop: Popup, cols: int, max_rows: int) -> list[str]:
    n = len(pop.items)
    visible = max(1, min(8, max_rows, n))
    start = max(0, min(pop.index - visible // 2, n - visible))
    lines: list[str] = []
    name_w = max([16] + [min(plat.str_width(item[0]), cols // 3) for item in pop.items[start:start + visible]]) if pop.kind == "slash" else 0
    for i in range(start, start + visible):
        sel = i == pop.index and pop.highlighted
        mark = f"{MINT}{BOLD}❯{RST}" if sel else " "
        if pop.kind == "emoji":
            name, emoji = pop.items[i]
            body = f"{emoji}  " + (f"{BOLD}{WHITE}:{name}:{RST}" if sel else f"{SLATE}:{name}:{RST}")
        elif pop.kind == "path":
            path = pop.items[i]
            leaf = path.rstrip("/").rpartition("/")[2] + ("/" if path.endswith("/") else "")
            body = f"{BOLD}{WHITE}{leaf}{RST}" if sel else f"{CYAN if path.endswith('/') else WHITE}{leaf}{RST}"
        elif pop.kind == "slash":
            name, kind, _cat, desc, _args = pop.items[i]
            name_s = plat.pad_to(plat.truncate_ansi(name, name_w), name_w)
            name_s = f"{BOLD}{WHITE}{name_s}{RST}" if sel else f"{CYAN}{name_s}{RST}"
            if not sel and kind == "custom":          # a skill, a command file, a plugin or a server's prompt: not Axon's own
                mark = f"{GOLD}◇{RST}"
            body = f"{name_s} {(WHITE if sel else SLATE)}{desc}{RST}"
        else:
            path = pop.items[i]
            if is_resource_mention(path):
                server, _, uri = path.partition(":")
                body = (f"{PURPLE}◆{RST} " + (f"{BOLD}{WHITE}{uri}{RST}" if sel else f"{WHITE}{uri}{RST}")
                        + f"  {DARK_SLATE}mcp:{server}{RST}")
            else:
                is_dir = path.endswith("/")
                parent, _, fname = path.rstrip("/").rpartition("/")
                fname += "/" if is_dir else ""
                name_c = CYAN if is_dir else WHITE
                body = (f"{BOLD}{name_c}{fname}{RST}" if sel else f"{name_c}{fname}{RST}") + (f"  {DARK_SLATE}{parent}/{RST}" if parent else "")
        lines.append(f"  {mark} {body}")
    more = []
    if start > 0:
        more.append(f"↑ {start}")
    if start + visible < n:
        more.append(f"↓ {n - start - visible}")
    hint = "tab complete · enter " + ("run" if pop.kind == "slash" else "insert") + " · esc dismiss"
    if pop.kind == "slash" and not pop.highlighted:
        hint = "tab or ↑↓ to pick · enter sends as typed · esc dismiss"
    elif pop.kind == "slash" and pop.start > 0:
        hint = "enter or tab insert · esc dismiss"
    elif pop.kind == "path":
        hint = "tab complete · esc dismiss"
    if pop.kind == "slash" and not pop.query:
        hint = "type to search all commands · " + hint.removeprefix("tab complete · ")
    if pop.kind == "file" and str(pop.items[pop.index]).endswith("/"):
        hint = "tab open folder · enter mention folder · esc dismiss"
    lines.append(f"    {DARK_SLATE}{'  '.join(more) + ('  ·  ' if more else '')}{hint}{RST}")
    return lines


def _top_rule(position: tuple[int, int] | None, width: int, color: str, title: str = "") -> str:
    """The line above the prompt. While browsing history it carries a counter: ── History 90/100 ────, and before a
    subagent's conversation the name of that subagent."""
    label = f"History {position[0]}/{position[1]}" if position is not None else safe_ansi_truncate(title, max(8, width - 8))
    if not label:
        return f"  {color}{'─' * width}{RST}"
    tail = max(2, width - 4 - plat.str_width(label))
    return f"  {color}──{RST} {DARK_SLATE if position is not None else CYAN}{label}{RST} {color}{'─' * tail}{RST}"


GHOST_KEY_HINT = "tab to accept"


def ghost_text(suggestion: str, width: int) -> str:
    """The suggested next prompt in dim text, followed by a smaller dim key hint when there is room."""
    hint = f"  {GHOST_KEY_HINT}"
    room = width - len(hint)
    if plat.str_width(suggestion) > room:
        room = width                        # too long to share the row with the hint: drop the hint
        hint = ""
    shown = safe_ansi_truncate(suggestion, room)
    return f"{SLATE}{shown}{RST}" + (f"{DARK_SLATE}{hint}{RST}" if hint else "")


def _selected_row(row: str, row_no: int, body: str, width: int, span: tuple[int, int], base: int) -> str:
    """One prompt row with the selected part (with the mouse, or in vim's visual mode) in reverse video; '' when none of it is."""
    cells = visual_cells(body, width)
    cols = [cells[i][1] for i in range(max(0, span[0] - base), min(len(body), span[1] - base)) if cells[i][0] == row_no]
    if not cols:
        return ""
    lo, hi = min(cols), max(cols)
    out, col = [], 0
    for ch in row:
        w = plat.char_width(ch)
        out.append(f"\033[7m{ch}\033[27m" if lo <= col <= hi else ch)
        col += w
    return f"{WHITE}{''.join(out)}{RST}"


def _menu_rows(st: EditorState, cols: int, room: int, at: int) -> list[str]:
    """What is chosen from while typing: the matches of Ctrl+R, of a /command or of an @file. *at*: their first row."""
    st.popup_at = (0, 0, 0)
    if st.search is not None:
        return _search_rows(st, cols, max(1, min(6, room - 2)))
    pop = st.popup()
    if pop is not None:
        rows = render_popup(pop, cols, max(1, room))
        listed = len(rows) - 1                                            # the last row says the keys
        st.popup_at = (at, listed, max(0, min(pop.index - listed // 2, len(pop.items) - listed)))
        return rows
    if not st.dismissed and re.fullmatch(r"/[\w:.-]+", st.buf):
        return [f"  {DARK_SLATE}No commands match \"{st.buf}\"{RST}"]
    return []


def build_frame(st: EditorState, chrome: PromptChrome, size: tuple[int, int] | None = None) -> tuple[list[str], tuple[int, int]]:
    """The prompt as rows, and where the cursor is: the text between two rules, and under it either the menu of what is
    being typed or the mode, the status line and the list of what works. *size*: columns and rows it may take."""
    cols, rows_total = size or plat.term_size()
    width = max(20, cols - 4)
    bash = st.buf.startswith("!")
    if bash:
        prefix = f"{AMBER}{BOLD}!{RST} "
        body, pos = st.buf[1:], max(0, st.pos - 1)
        rule_color = AMBER
    else:
        prefix = f"{CYAN}{BOLD}[{chrome.subagent_label}]{RST} {CYAN}{BOLD}❯{RST} " if chrome.subagent_label else f"{CYAN}{BOLD}❯{RST} "
        body, pos = st.buf, st.pos
        rule_color = _PROMPT_COLOR or DARK_SLATE
    pw = plat.str_width(prefix)
    text_w = max(8, cols - 3 - pw)
    st.text_width = text_w
    rows, crow, ccol = layout_rows(body, text_w, pos)
    max_rows = max(3, rows_total - 6)
    first = max(0, min(crow - max_rows // 2, len(rows) - max_rows)) if len(rows) > max_rows else 0
    shown = rows[first:first + max_rows]
    st.text_at = (len(shown), first, 2 + pw, int(bash))
    lines = [_top_rule(st.history_position(), width, rule_color, chrome.title)]
    if not body and st.ghost and st.search is None and not chrome.title:
        lines.append(f"  {prefix}{ghost_text(st.ghost, text_w)}")
    elif not body:
        hint = ("shell mode · run a command, then Axon responds to its output (esc to leave)" if bash
                else chrome.hint or "Ask anything · / commands · @ files · ! shell · # memory · ? shortcuts")
        lines.append(f"  {prefix}{DARK_SLATE}{whole_parts(hint, text_w)}{RST}")
    else:
        for i, row in enumerate(shown):
            lead = prefix if (first + i) == 0 else " " * pw
            styled = (f"{GOLD}{row}{RST}" if bash else highlight_prompt_syntax(row, allow_prefix=(first + i) == 0))
            span = st.marked or (st.vim.selection(st) if st.vim is not None else None)
            if span is not None:
                styled = _selected_row(row, first + i, body, text_w, span, 1 if bash else 0) or styled
            if st.spell is not None and not bash and st.search is None:
                from axon.ui.spellcheck import underline_row
                styled = underline_row(styled, row + ("" if first + i == len(rows) - 1 else " "), st.spell)
            if first + i == crow:
                rest, more = st.mid_prompt_ghost()
                if rest and plat.str_width(row) + plat.str_width(rest) + 4 <= text_w:
                    styled += f"{SLATE}{rest}{RST}" + (f" {DARK_SLATE}+{more}{RST}" if more else "")
            lines.append(f"  {lead}{styled}")
    cursor = (1 + crow - first, 2 + pw + ccol)
    lines.append(f"  {rule_color}{'─' * width}{RST}")
    menu = _menu_rows(st, cols, rows_total - len(lines) - 2, len(lines))
    said = chrome.notice or (st.notice if st.search is None else "")
    notice = f"  {DARK_SLATE}{safe_ansi_truncate(said, width)}{RST}" if said else ""
    chrome.work_at = -1
    if menu:                                   # right under the text it belongs to; the rest comes back when it closes
        return lines + menu + ([notice] if notice else []), cursor
    chrome.effort = st.effort or chrome.effort
    lines.append(notice or status_line(st.mode, chrome, width, st.vim.label if st.vim is not None and not chrome.hide_vim else ""))
    lines += [safe_ansi_truncate(row, cols - 1) for row in st.status_rows]
    if chrome.work_rows:
        lines.append("")
        chrome.work_at = len(lines)
        lines += chrome.work_rows
    return lines, cursor


# ─────────────────────────────────────────────────────────────────────────────
# Plain fallback
# ─────────────────────────────────────────────────────────────────────────────

def _plain_input(mode: str, chrome: PromptChrome) -> tuple[str, str | None, int]:
    width = max(40, term_width() - 4)
    sys.stdout.write(f"  {DARK_SLATE}{'─' * width}{RST}\n{status_line(mode, chrome, width)}\n"
                     f"  {DARK_SLATE}/help lists the commands{RST}\n")
    sys.stdout.flush()
    label = f"  {CYAN}[{chrome.subagent_label}]{RST} › " if chrome.subagent_label else "  › "
    try:
        line = input(label)
    except EOFError:
        if plat.IS_WINDOWS:
            # Ctrl+C at a Windows input() can surface as EOFError followed by KeyboardInterrupt.
            time.sleep(0.05)
        return ("/exit", None, 0)
    if line.strip():
        add_history(line)
    return (line.strip(), None, 0)


# ─────────────────────────────────────────────────────────────────────────────
# Interactive editor
# ─────────────────────────────────────────────────────────────────────────────

_IMAGE_EXT_RE = re.compile(r"\.(png|jpe?g|gif|webp|bmp)\b", re.IGNORECASE)


_PASTE_CONTROL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def strip_paste_controls(text: str) -> str:
    """Pasted text without terminal control characters (ESC, BEL, C1 ...; newlines and tabs stay). The prompt
    echoes its buffer to the terminal, so a pasted escape sequence would otherwise run there."""
    return _PASTE_CONTROL_RE.sub("", plat.normalize_newlines(text))


def _paste_text(text: str) -> str:
    """Normalize pasted text; pasted image file paths become [Image #N] attachment chips."""
    text = strip_paste_controls(text)
    if _IMAGE_EXT_RE.search(text):
        try:
            from axon.agent.images import compact_image_paths
            compacted, attachments = compact_image_paths(text)
            if attachments:
                return compacted
        except Exception:
            pass
    return text


def _clipboard_insert() -> str:
    """Ctrl+V: an image on the clipboard becomes an attachment token, else clipboard text."""
    try:
        from axon.agent.images import compact_image_paths, get_images_cache_dir, save_clipboard_image
        dest = get_images_cache_dir() / f"clip_{time.time_ns()}.png"
        saved = ""
        try:
            if save_clipboard_image(dest):
                saved = str(dest)
        except Exception:
            saved = ""
        if not saved:  # Linux / BSD: wl-paste or xclip
            from axon.ui.clipboard import _LAST_IMAGE_PATH, paste_image_to
            if paste_image_to(dest):
                saved = _LAST_IMAGE_PATH[0] or str(dest)
        if saved:
            chip = compact_image_paths(f"{saved} ")[0]
            if chip.strip() != saved:
                return chip
    except Exception:
        pass
    try:
        from axon.ui.clipboard import paste_from_clipboard
        return _paste_text(paste_from_clipboard() or "")
    except Exception:
        return ""


_CONTEXT_MARK = "# ── Axon's last reply, removed when you save ──"


def _last_reply_context() -> str:
    """The previous reply as #-commented lines above the prompt (setting editor_show_last_response)."""
    agent = _prompt_agent()
    if not getattr(getattr(agent, "settings", None), "editor_show_last_response", False):
        return ""
    for msg in reversed(list(getattr(getattr(agent, "conversation", None), "messages", []) or [])):
        if msg.get("role") == "assistant" if isinstance(msg, dict) else getattr(msg, "role", "") == "assistant":
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            if isinstance(content, list):
                content = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
            if str(content or "").strip():
                body = "\n".join(f"# {ln}".rstrip() for ln in str(content).strip().splitlines())
                return f"{_CONTEXT_MARK}\n{body}\n{_CONTEXT_MARK}\n\n"
    return ""


def _edit_externally(text: str, context: str = "") -> str | None:
    fd, path = tempfile.mkstemp(suffix=".md", prefix="axon_prompt_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(context + text)
        with plat.cooked_terminal():
            try:
                subprocess.call(plat.editor_command() + [path])
            except (FileNotFoundError, OSError):
                return None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            result = f.read().rstrip("\n")
        if context and result.startswith(_CONTEXT_MARK):     # the comment block goes, whatever was edited below it
            end = result.find(_CONTEXT_MARK, len(_CONTEXT_MARK))
            if end != -1:
                result = result[end + len(_CONTEXT_MARK):].lstrip("\n")
        return result
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


REWIND = "__REWIND__"
TRACE_CYCLE = "__TRACE_CYCLE__"
_last_empty_ctrl_c = 0.0

# Keys that end the prompt and hand a command to the REPL (default bindings; see keybindings.py).
_SHORTCUT_COMMANDS = {"ctrl-t": "/todos", "alt-l": TRACE_CYCLE, "ctrl-o": "/transcript", "ctrl-f": "/transcript", "alt-p": "/model",
                      "alt-t": "/thinking"}
_ACTION_COMMANDS = {"app:todos": "/todos", "app:traceCycle": TRACE_CYCLE, "app:transcript": "/transcript",
                    "app:modelPicker": "/model", "app:menu": "/menu",
                    "app:thinkingToggle": "/thinking", "app:fastToggle": "/fast"}


# ─────────────────────────────────────────────────────────────────────────────
# Vim mode / prompt agent (module state set by /vim and Renderer.attach)
# ─────────────────────────────────────────────────────────────────────────────

_VIM_ENABLED = False
_ACTIVE_EDITOR: "EditorState | None" = None
_PROMPT_AGENT: Any = None


def set_vim_mode(enabled: bool) -> bool:
    """Turn vim editing on/off for the prompt (takes effect immediately, also mid-prompt)."""
    global _VIM_ENABLED
    _VIM_ENABLED = bool(enabled)
    st = _ACTIVE_EDITOR
    if st is not None:
        if _VIM_ENABLED and st.vim is None:
            from axon.ui.vim import VimState
            st.vim = VimState()
        elif not _VIM_ENABLED:
            st.vim = None
    return _VIM_ENABLED


def vim_mode_enabled() -> bool:
    return _VIM_ENABLED


def vim_mode_label() -> str:
    """NORMAL, INSERT, VISUAL or VISUAL LINE while vim mode is on (for the status-line JSON), else ''."""
    if not _VIM_ENABLED:
        return ""
    st = _ACTIVE_EDITOR
    vim = getattr(st, "vim", None) if st is not None else None
    return getattr(vim, "status_name", "INSERT") if vim is not None else "INSERT"


_PROMPT_COLOR = ""
_NAMED_PROMPT_COLORS = {"red": 203, "orange": 215, "yellow": 221, "green": 114, "cyan": 80, "blue": 75,
                        "purple": 141, "pink": 211, "gray": 245, "grey": 245}


def set_prompt_color(name: str | None) -> str:
    """Colour of the prompt's rules (/color). 'default'/None restores the theme colour."""
    global _PROMPT_COLOR
    n = str(name or "default").strip().lower()
    if n in ("", "default", "none"):
        _PROMPT_COLOR = ""
    elif n.startswith("\033[") or n.startswith("\x1b["):
        _PROMPT_COLOR = n
    elif n in _NAMED_PROMPT_COLORS:
        from axon.ui.theme import prompt_color_sgr    # darker indices on the light theme
        _PROMPT_COLOR = prompt_color_sgr(n)
    else:
        raise ValueError(f"unknown prompt colour {name!r}")
    return n


def set_prompt_agent(agent: Any) -> None:
    """Agent whose settings feed the status line under the prompt (weakly referenced)."""
    global _PROMPT_AGENT
    if agent is None:
        _PROMPT_AGENT = None
        return
    try:
        import weakref
        _PROMPT_AGENT = weakref.ref(agent)
    except TypeError:
        _PROMPT_AGENT = lambda: agent  # noqa: E731 - objects without weakref support


def _prompt_agent() -> Any:
    ref = _PROMPT_AGENT
    return ref() if callable(ref) else None


# ─────────────────────────────────────────────────────────────────────────────
# Key handling (pure: no terminal I/O, so scripted key sequences can be tested)
# ─────────────────────────────────────────────────────────────────────────────

class PromptEditor:
    """Applies keys to an EditorState. ``handle`` returns None (keep editing) or an outcome:
    ("submit", None) · ("finish", value) · ("raise", exc_type) · ("ui", "editor"|"finder"|"redraw"|"suspend")."""

    def __init__(self, st: EditorState, resolver: Any = None) -> None:
        self.st = st
        if resolver is None:
            from axon.ui.keybindings import KeyResolver
            resolver = KeyResolver()
        self.resolver = resolver

    def handle(self, key: str) -> tuple[str, Any] | None:
        global _last_empty_ctrl_c
        st = self.st
        st.notice = ""
        if key != "esc":
            st.last_esc = 0.0
        if key != "ctrl-d":
            st.last_ctrl_d = 0.0
        if key != "ctrl-c":
            _last_empty_ctrl_c = 0.0
        if st.search is not None:
            from axon.ui.keybindings import translate
            return self._search_key(translate("HistorySearch", key))
        if key == "resize":
            return None
        if st.marked is not None:
            if key == "ctrl-c":                       # it would clear the prompt: with a selection it copies, as everywhere
                st.copy_marked()
                return None
            span, st.marked = st.marked, None
            if key in ("backspace", "delete") or len(key) == 1 and key >= " " or key.startswith(plat.PASTE_PREFIX):
                st._drop_marked(span)
                if key in ("backspace", "delete"):
                    return None
        if key.startswith(plat.PASTE_PREFIX):
            if st.vim is not None and st.vim.mode != "insert":
                st.vim.begin_insert(st)
            st.insert_paste(_paste_text(key[len(plat.PASTE_PREFIX):]))
            return None
        if st.vim is not None and not self.resolver.pending and st.vim.handle(st, key):
            return None
        if st.popup() is not None and not self.resolver.pending:
            from axon.ui.keybindings import translate
            key = translate("Autocomplete", key) or key
        action, raw = self.resolver.feed(key)
        if action is not None:
            if action.startswith("command:"):
                return ("finish", "/" + action.split(":", 1)[1])
            return self.do(action)
        for k in raw:
            if k == "?" and not st.buf:
                return ("finish", "/kb")
            if len(k) == 1 and (k >= " " or k == "\t"):
                st.insert(k)
        return None

    def _open_mid_prompt_list(self) -> bool:
        return _open_mid_prompt_list_of(self.st)

    def _kill_agents(self) -> tuple[str, Any] | None:
        """Ctrl+X Ctrl+K: stop every running background subagent, after a second press within three seconds."""
        global _KILL_ARMED_AT
        st = self.st
        agent = _prompt_agent()
        if not _agents_running(agent):
            st.notice = "no background agents are running"
            return None
        now = time.monotonic()
        if now - _KILL_ARMED_AT > KILL_CONFIRM_S:
            _KILL_ARMED_AT = now
            st.notice = "press ctrl+x ctrl+k again to stop all background agents"
            return None
        _KILL_ARMED_AT = 0.0
        stopped = agent.subagents.cancel_all()
        st.notice = f"stopped {stopped} background agent{'s' if stopped != 1 else ''}"
        return None

    def _search_key(self, key: str) -> tuple[str, Any] | None:
        st = self.st
        assert st.search is not None
        if key == "ctrl-r":
            st.search_update(step=1)
        elif key in ("up", "down"):
            st.search_update(step=1 if key == "down" else -1)
        elif key == "ctrl-a":
            st.search_scope()
        elif key == "backspace":
            st.search = st.search[:-1]
            st.search_update()
        elif key in ("ctrl-c", "ctrl-g"):
            st.search_end(accept=False)
        elif key == "enter":
            st.search_end(accept=True)
            return ("submit", None)
        elif key in ("tab", "esc", "right", "left", "home", "end"):
            st.search_end(accept=True)
        elif len(key) == 1 and key >= " ":
            st.search += key
            st.search_update()
        elif key.startswith(plat.PASTE_PREFIX):
            st.search += strip_paste_controls(key[len(plat.PASTE_PREFIX):]).replace("\n", " ")
            st.search_update()
        elif key != "resize":
            st.search_end(accept=True)
        return None

    def do(self, action: str) -> tuple[str, Any] | None:  # noqa: C901 - one flat dispatch table
        global _last_empty_ctrl_c
        st = self.st
        pop = st.popup()
        bash = st.buf.startswith("!")
        if action == "chat:submit":
            if pop is not None and pop.highlighted:
                if st.accept_completion(pop, for_submit=True):
                    return ("submit", None)
            elif pop is not None:
                return ("submit", None)         # nothing highlighted: the text goes as typed
            elif st.pos == len(st.buf) and st.buf.endswith("\\"):
                st.buf = st.buf[:-1]
                st.pos -= 1
                st.insert("\n")
            else:
                return ("submit", None)
        elif action == "chat:newline":
            st.insert("\n")
        elif action in ("chat:queueSubmit", "chat:sendNow"):
            return ("submit", None)             # nothing is running at the idle prompt, so both just send
        elif action == "chat:killAgents":
            return self._kill_agents()
        elif action == "chat:complete":
            if pop is not None:
                st.accept_completion(pop)
            elif bash:
                st.shell_history_complete()
            elif self._open_mid_prompt_list():
                pass
            else:
                st.notice = "shift+tab cycles the permission mode"   # Tab only completes (CC parity)
        elif action == "chat:cycleMode":
            st.mode = cycle_mode(st.mode, 1, locked_modes())
        elif action in ("cursor:up", "cursor:down"):
            delta = -1 if action == "cursor:up" else 1
            if pop is not None:
                st.popup_index = 0 if not pop.highlighted else (pop.index + delta) % len(pop.items)
                st.popup_moved = True
            elif not st.move_visual(delta):
                st.history_step(delta)
        elif action == "history:prev":
            st.history_step(-1)
        elif action == "history:next":
            st.history_step(1)
        elif action == "history:search":
            st.search_start()
        elif action == "chat:cancel":
            now = time.monotonic()
            if pop is not None:
                st.dismissed = True
            elif bash and st.buf == "!":
                st.set_text("")
            elif now - st.last_esc < 0.6:
                st.last_esc = 0.0
                if not st.buf:
                    return ("finish", REWIND)
                st.clear()
                st.notice = "draft cleared · ↑ to restore"
            else:
                st.last_esc = now
                st.notice = "esc again to clear the draft" if st.buf else "esc again to rewind"
        elif action == "chat:interrupt":
            if st.buf:
                st.clear()
                st.notice = "draft cleared · ↑ to restore · ctrl+c again on an empty prompt to exit"
            else:
                now = time.monotonic()
                if now - _last_empty_ctrl_c < 1.5:
                    _last_empty_ctrl_c = 0.0
                    return ("raise", EOFError)
                _last_empty_ctrl_c = now
                st.notice = "press ctrl+c again to exit"
        elif action == "chat:exit":
            if st.buf:
                st.delete()
            else:
                now = time.monotonic()
                if now - st.last_ctrl_d < 1.5:
                    return ("raise", EOFError)
                st.last_ctrl_d = now
                st.notice = "press ctrl+d again to exit"
        elif action == "edit:backspace":
            if bash and st.buf == "!":
                st.set_text("")
            else:
                st.backspace()
        elif action == "edit:delete":
            st.delete()
        elif action == "cursor:left":
            if not st.buf:
                return ("finish", SWITCH_SESSION)
            st.pos = max(0, st.pos - 1)
        elif action == "cursor:right":
            if pop is not None and pop.kind == "file" and st.pos == len(st.buf):
                st.accept_completion(pop)
            else:
                st.pos = min(len(st.buf), st.pos + 1)
        elif action == "cursor:wordLeft":
            st.pos = st.word_left()
        elif action == "cursor:wordRight":
            st.pos = st.word_right()
        elif action == "cursor:lineStart":
            st.pos = st.line_bounds()[0]
        elif action == "cursor:lineEnd":
            st.pos = st.line_bounds()[1]
        elif action == "edit:killToEnd":
            st.kill(st.pos, st.line_bounds()[1])
        elif action == "edit:killToStart":
            if bash and st.buf == "!":
                st.set_text("")
            else:
                start = st.line_bounds()[0]
                st.kill(start - 1 if st.pos == start and start > 0 else start, st.pos)   # repeat: across lines
        elif action == "edit:killWord":
            st.kill(st.space_left(), st.pos)
        elif action == "edit:killWordBack":
            st.kill(st.word_left(), st.pos)
        elif action == "edit:killWordForward":
            st.kill(st.pos, st.word_right())
        elif action == "edit:yank":
            st.yank()
        elif action == "edit:yankPop":
            st.yank(cycle=True)
        elif action == "edit:undo":
            st.undo_last()
        elif action == "chat:stash":
            global _STASH
            if st.buf:
                _STASH = (st.buf, st.pos, dict(st.pastes))
                st._snapshot()
                st.set_text("")
                st._changed()
                st.notice = "prompt stashed · ctrl+s on an empty prompt restores it"
            elif _STASH is not None:
                text, pos, pastes = _STASH
                _STASH = None
                st.pastes = {**st.pastes, **pastes}
                st.set_text(text, pos)
                st._changed()
                st.dismissed = True
        elif action == "chat:expandPaste":
            m = st.chip_at_cursor()
            if m is None:
                st.notice = "no pasted text here to expand"
            elif len(st.pastes[int(m.group(1))]) <= EXPAND_INLINE_CHARS:
                st.expand_chip(m)
            else:
                st.pos = m.end()
                return ("ui", "pasteedit")
        elif action == "chat:paste":
            pasted = _clipboard_insert()
            if pasted:
                st.insert_paste(pasted)
            else:
                st.notice = "clipboard is empty"
        elif action == "app:vimToggle":
            on = set_vim_mode(not vim_mode_enabled())
            if on and st.vim is None:
                from axon.ui.vim import VimState
                st.vim = VimState()
            elif not on:
                st.vim = None
            st.notice = f"vim mode {'on' if on else 'off'}"
        elif action in ("app:effortUp", "app:effortDown"):
            from axon.commands.model_cmds import step_effort
            agent = _prompt_agent()
            if agent is not None:
                st.notice = step_effort(agent, 1 if action == "app:effortUp" else -1)
                st.effort = str(agent.settings.effort)
        elif action in _ACTION_COMMANDS:
            return ("keep", _ACTION_COMMANDS[action])     # a panel: the draft and vim state come back afterwards
        elif action == "chat:externalEditor":
            return ("ui", "editor")
        elif action == "app:fileFinder":
            return ("ui", "finder")
        elif action == "app:redraw":
            return ("ui", "redraw")
        elif action == "app:suspend":
            return ("ui", "suspend")
        return None


def _open_mid_prompt_list_of(st: EditorState) -> bool:
    """Tab on a /word partway through the prompt: insert the only match, or open the list of several."""
    if st.search is not None or st.buf.startswith("!"):
        return False
    m = _SLASH_RE.search(st.buf[:st.pos])
    if m is None or m.start(1) == 1 or "/" in m.group(1):
        return False
    items = mid_prompt_matches(m.group(1), st.cwd)
    if not items:
        return False
    if len(items) == 1 and m.group(1):
        st.accept_completion(Popup("slash", items, m.group(1), m.start(1) - 1))
        return True
    st.mid_list_open = True
    st.dismissed = False
    st.popup_index = 0
    return True


_KILL_ARMED_AT = 0.0
KILL_CONFIRM_S = 3.0


def _status_rows(agent: Any, idle: bool = False) -> list[str]:
    if agent is None:
        return []
    try:
        from axon.commands.workspace_cmds import loop_status_rows
        from axon.ui.statusline import prompt_status_rows
        return prompt_status_rows(agent, idle=idle) + loop_status_rows(agent)
    except Exception:
        return []


def _cancel_loop_wakeup(agent: Any) -> bool:
    """Esc or Ctrl+C while a self-paced /loop waits for its next run stops it."""
    if agent is None:
        return False
    try:
        from axon.commands.workspace_cmds import cancel_wakeup
        return cancel_wakeup(agent)
    except Exception:
        return False


def _agents_running(agent: Any) -> bool:
    mgr = getattr(agent, "subagents", None)
    try:
        return any(t.status == "running" for t in mgr.all_tasks()) if mgr is not None else False
    except Exception:
        return False


# Ghost-text suggestion (see axon.agent.suggest): Tab / End / Right at the empty bar accept it;
# typing, Esc, Up and Ctrl+C dismiss it. Enter does nothing special.
_GHOST_ACCEPT_KEYS = ("tab", "right", "end")
_GHOST_DISMISS_KEYS = ("esc", "up", "ctrl-c")


def _suggestion_box(agent: Any, subagent_label: str | None) -> Any:
    """The agent's SuggestionBox, or None (no agent, a subagent view, or an older agent object)."""
    box = getattr(agent, "suggestions", None)
    ok = not subagent_label and callable(getattr(box, "snapshot", None)) and callable(getattr(box, "clear", None))
    return box if ok else None


def _sync_ghost(st: EditorState, box: Any, seen: int) -> int:
    """Show the box's suggestion when it changed and the bar is empty. Returns the version now seen."""
    text, version = box.snapshot()
    if version == seen:
        return seen
    if text and st.buf:
        box.clear()                 # the user is already typing: drop it for good
        return box.snapshot()[1]
    st.ghost = text
    return version


def _is_typing(key: str) -> bool:
    return (len(key) == 1 and key >= " ") or key.startswith(plat.PASTE_PREFIX)


def _accept_ghost(st: EditorState, box: Any) -> None:
    """Move the suggestion into the buffer (editable, cursor at the end)."""
    st._snapshot()
    st.set_text(st.ghost)
    st.ghost = ""
    box.clear()


def _dismiss_ghost(st: EditorState, box: Any) -> None:
    st.ghost = ""
    box.clear()


def new_editor(agent: Any, cwd: Path, mode: str = "default") -> EditorState:
    """An empty prompt with the settings that both the waiting prompt and the one under a running turn follow."""
    settings = getattr(agent, "settings", None)
    st = EditorState(mode=mode, cwd=cwd, emoji_enabled=getattr(settings, "emoji_completion_enabled", True) is not False)
    try:
        st.window_tokens = int(agent.context.context_window(settings.model))
        st.large_input_setting = int(getattr(settings, "large_input_tokens", 0) or 0)
    except Exception:
        pass
    return st


def clean_invisible(st: EditorState) -> bool:
    """Removes what a terminal draws as nothing, from the prompt and its pasted chips. That Enter sends nothing."""
    cleaned, removed = strip_invisible(st.buf)
    clean_pastes = {n: strip_invisible(text) for n, text in st.pastes.items()
                    if re.search(rf"\[Pasted text #{n}(?: \+\d+ lines)?\]", st.buf)}
    removed += sum(r for _t, r in clean_pastes.values())
    if not removed:
        return False
    for n, (text, _r) in clean_pastes.items():
        st.pastes[n] = text
    st._snapshot()
    st.set_text(cleaned)
    st.notice = invisible_notice(removed)
    return True


def take_text(st: EditorState, agent: Any, session_id: str = "") -> tuple[str, str]:
    """(what Enter sends, with the pasted texts in it; how the timeline shows it). It joins the prompt history and the
    prompt is empty again."""
    shown = st.buf.strip()
    text = expand_for_send(st.buf, st.pastes, _prompt_limit(agent)).strip()
    if text:
        try:
            from axon.providers.keystore import redact_command_line
            shown = redact_command_line(shown)
        except Exception:
            pass
        chips = {int(m.group(1)): st.pastes[int(m.group(1))] for m in PASTE_CHIP_RE.finditer(shown) if int(m.group(1)) in st.pastes}
        add_history(shown if chips else text, session_id, chips)
        shown = echo_text(shown, st.pastes)
    st.set_text("")
    st.pastes = {}
    st._changed()
    return text, shown


def for_axon(line: str) -> bool:
    """A command, a shell command or a memory note: never a message for the subagent on screen, or for the model."""
    return line.startswith(("/", "!")) or line.startswith("#") and "\n" not in line and not line.startswith("#!")


def read_input(
    mode: str = "default",
    effort: str = "high",
    prompt: str = "",
    subagents: list[Any] | None = None,
    active_idx: int = 0,
    plan_summary: str | None = None,
    queue_summary: str | None = None,
    subagent_label: str | None = None,
    **kwargs: Any,
) -> tuple[str, str | None, int]:
    """Read one prompt. Returns (text, new_mode_if_changed, 0).

    Keyword extras: ``initial`` (prefill the editor, e.g. a recalled queued prompt), ``cwd`` (history + completion scope; defaults to the attached agent's
    workspace, else the process cwd), ``session_id``, ``agent`` (status line source; defaults to
    the agent registered by ``set_prompt_agent``), ``vim_mode`` (override).

    While the prompt is empty and idle, setting ``axon.commands.workspace_cmds.LOOP_WAKE`` makes
    this return ``("", None, 0)`` so the REPL drains ``agent.message_queue`` (e.g. a /loop run).

    Special results: "__SWITCH_SESSION__" (← on empty prompt), "__REWIND__" (Esc Esc on empty
    prompt), "__TRACE_CYCLE__" (Alt+L), "/todos" (Ctrl+T), "/transcript" (Ctrl+O or Ctrl+F), "/model" (Alt+P), "/thinking"
    (Alt+T), "/kb" ("?" on empty prompt). Raises EOFError on Ctrl+C or Ctrl+D pressed
    twice on an empty line.
    """
    global _ACTIVE_EDITOR
    session_id = str(kwargs.get("session_id") or "")
    chrome = PromptChrome(effort=effort, plan_summary=plan_summary, queue_summary=queue_summary,
                          subagent_label=subagent_label)
    if not plat.is_interactive():
        return _plain_input(mode, chrome)

    agent = kwargs.get("agent") or _prompt_agent()
    cwd_arg = kwargs.get("cwd") or getattr(getattr(agent, "settings", None), "workspace", None)
    cwd = Path(cwd_arg) if cwd_arg else Path.cwd()
    plat.setup_console()
    try:
        from axon.ui.screen_log import set_tag
        set_tag(None)              # whatever prints after the prompt (commands) is not a transcript block
    except ImportError:
        pass
    history, history_pastes = history_entries(cwd=str(cwd))
    st = new_editor(agent, cwd, mode)
    st.history, st.history_pastes = history, history_pastes
    vim_on = kwargs.get("vim_mode")
    global _RESTORE_VIM
    if vim_on if vim_on is not None else _VIM_ENABLED:
        from axon.ui.vim import VimState
        st.vim = _RESTORE_VIM if _RESTORE_VIM is not None else VimState()
    _RESTORE_VIM = None
    prompt_settings = getattr(agent, "settings", None)
    try:
        from axon.ui.spellcheck import checker_for
        st.spell = checker_for(prompt_settings)
    except Exception:
        st.spell = None
    try:
        from axon.ui.statusline import status_line_config
        cfg = status_line_config(prompt_settings) or {}
        chrome.hide_vim = cfg.get("hideVimModeIndicator") is True or cfg.get("hide_vim_mode_indicator") is True
    except Exception:
        pass
    st.status_rows = _status_rows(agent)
    initial = kwargs.get("initial") or prompt
    try:  # keys typed while the previous turn was finishing are not lost
        from axon.ui.in_flight import take_type_ahead
        ahead = take_type_ahead()
    except (ImportError, AttributeError):
        ahead = ""
    if ahead:
        initial = f"{initial}{ahead}" if initial else ahead
    global _RESIZE_DRAFT
    restored = _RESIZE_DRAFT
    if restored is not None:       # what was typed before a window resize redrew the screen
        _RESIZE_DRAFT = None
        initial = ""
        # Keys typed while a turn ran follow the draft; they would otherwise be lost with `initial`.
        st.set_text(restored[0] + ahead, len(restored[0]) + len(ahead) if ahead else restored[1])
        st.pastes = dict(restored[2])   # [Pasted text #N] chips still expand to their content
    if initial:
        st.set_text(str(initial))
    editor = PromptEditor(st)
    wake = _loop_wake_event()
    box = _suggestion_box(agent, subagent_label)
    seen = _sync_ghost(st, box, -1) if box is not None else -1
    frame = LiveFrame()
    sys.stdout.write("\n")
    _ACTIVE_EDITOR = st

    def changed_mode() -> str | None:
        return st.mode if st.mode != mode else None

    def open_row(task: Any) -> None:
        from axon.ui.agent_panel import open_console
        frame.clear()                      # the console takes these rows; the prompt comes back after Esc
        open_console(agent, everything=True, target=task)
        st.status_rows = _status_rows(agent)

    from axon.ui.work_list import WorkList
    work = WorkList(agent, console=open_row)

    said = ("", 0.0)                       # the notice on screen, and until when it hides the row it stands in

    def draw(measure: bool = False) -> None:
        nonlocal said
        if st.notice != said[0]:
            said = (st.notice, time.monotonic() + NOTICE_S)
        work.describe(chrome, plat.term_size())
        frame.render(*build_frame(st, chrome))
        if clicks is not None:
            (clicks.measure if measure else clicks.update)(frame)
        elif mouse is not None:
            mouse.follow(frame, bool(st.buf) and st.search is None, measure)

    def finish(value: str) -> tuple[str, str | None, int]:
        frame.clear()
        if value:
            work.back()                    # what a command prints belongs to the main conversation
        return (value, changed_mode(), 0)

    def submit() -> tuple[str, str | None, int]:
        frame.clear()
        text, shown = take_text(st, agent, session_id)
        if text:
            work.back()
            _echo_submitted(shown, chrome)
        return (text, changed_mode(), 0)

    width0 = term_width()          # the real window (shutil's size prefers a stale $COLUMNS)
    resized_at = 0.0
    spell_seen = st.spell.version if st.spell is not None else 0
    from axon.ui.fullscreen import active as fullscreen_active
    clicks = None if fullscreen_active() else ClickMap.for_prompt(agent)   # click a block above the prompt -> expand it in the transcript
    mouse = None if fullscreen_active() or clicks is not None else PromptMouse.for_prompt(agent)
    try:
        with plat.raw_terminal(isig=False, bracketed_paste=True):
            draw(measure=True)
            while True:
                try:
                    waiting_for_suggestion = box is not None and bool(getattr(box, "pending", False))
                    if st.spell is not None or editor.resolver.pending:    # checker answers and chord timeouts come by themselves
                        waiting_for_suggestion = True
                    key = plat.read_key(timeout=0.25 if (wake is not None or resized_at or waiting_for_suggestion)
                                        else (1.0 if chrome.work_rows or st.notice else None))
                except EOFError:
                    frame.clear()
                    raise
                if st.spell is not None and st.spell.version != spell_seen:   # answers arrived: underline them
                    spell_seen = st.spell.version
                    draw()
                if key == "resize":
                    resized_at = time.monotonic()      # wait until the user stops dragging the window
                    continue
                if key is None and resized_at and time.monotonic() - resized_at >= 0.25:
                    resized_at = 0.0
                    if term_width() != width0:
                        # The terminal re-wrapped everything already printed: hand back so the REPL redraws
                        # the conversation at the new width (the draft is kept).
                        _RESIZE_DRAFT = _resize_draft(st)
                        return (RESIZE_REDRAW, changed_mode(), 0)
                    draw(measure=True)
                    continue
                if key and mouse is not None:
                    if key.startswith(plat.MOUSE_PREFIX):
                        key = mouse.key(key)
                        if not key:
                            if mouse.away:
                                draw()
                            continue
                    elif key.startswith(plat.CPR_PREFIX):
                        mouse.located(key, frame)
                        continue
                    else:
                        mouse.away = False
                if key and clicks is not None and key.startswith(plat.MOUSE_PREFIX):
                    key = clicks.in_prompt(key) or key      # with click-to-expand on, the prompt still selects
                if key and key.startswith((plat.MOUSE_PREFIX, plat.CPR_PREFIX)):
                    target = clicks.target(key) if clicks is not None else None
                    if target is not None:
                        _open_transcript_from_prompt(agent, target)
                        if term_width() != width0:
                            _RESIZE_DRAFT = _resize_draft(st)
                            return (RESIZE_REDRAW, changed_mode(), 0)
                        draw()
                    continue
                if key is None:
                    if st.notice and time.monotonic() > said[1]:
                        st.notice = ""
                        draw()
                    if editor.resolver.expire():
                        st.notice = "chord cancelled: the next key did not come within 3 seconds"
                        draw()
                    if box is not None and not resized_at:
                        shown_before = st.ghost
                        seen = _sync_ghost(st, box, seen)       # a suggestion that arrived while we wait
                        if st.ghost != shown_before:
                            draw()
                    before = (st.status_rows, chrome.work_rows, chrome.title)
                    st.status_rows = _status_rows(agent, idle=True)    # the bar is live: agents progress while you type
                    work.describe(chrome, plat.term_size())
                    if before != (st.status_rows, chrome.work_rows, chrome.title) and not resized_at:
                        draw()
                    if wake is not None and wake.is_set() and not st.buf:
                        wake.clear()
                        return finish("")
                    if _inbox_waiting():      # the web page asked for something: step aside, the draft comes back
                        _RESIZE_DRAFT = _resize_draft(st)
                        return finish("")
                    continue
                if key.startswith(plat.SELECT_PREFIX):
                    st.drag(key)
                    draw()
                    continue
                if key.startswith(plat.CLICK_PREFIX):
                    row, col = map(int, key.split(":")[1:])
                    key = "" if mouse is None and chrome.work_at >= 0 and work.click(row - chrome.work_at) else st.click(row, col)
                    if not key:
                        draw()
                        continue
                if st.search is None and not editor.resolver.pending and work.nav(key, not st.buf):
                    st.notice, work.said = work.said, ""
                    draw()
                    continue
                if (key == "esc" or (key == "ctrl-c" and not st.buf)) and st.search is None and st.popup() is None \
                        and _cancel_loop_wakeup(agent):
                    st.notice = "Pending wakeup cancelled"
                    st.status_rows = _status_rows(agent)
                    draw()
                    continue
                if st.ghost and box is not None and st.search is None and not chrome.title:
                    if key in _GHOST_ACCEPT_KEYS:
                        _accept_ghost(st, box)
                        seen = box.snapshot()[1]
                        draw()
                        continue
                    if key in _GHOST_DISMISS_KEYS or _is_typing(key):
                        _dismiss_ghost(st, box)
                        seen = box.snapshot()[1]
                outcome = editor.handle(key)
                if st.ghost and st.buf and box is not None:     # e.g. a history entry filled the bar
                    _dismiss_ghost(st, box)
                    seen = box.snapshot()[1]
                if outcome is not None:
                    kind, value = outcome
                    if kind == "submit":
                        reader = work.reader()
                        if clean_invisible(st) or reader is not None and not st.buf.strip():
                            draw()
                            continue
                        if st.buf.strip() == "/main" and work.back():
                            st.set_text("")
                            draw()
                            continue
                        if reader is not None and not for_axon(st.buf.strip()):
                            from axon.ui.subagent_monitor import send_to_agent
                            st.notice = send_to_agent(agent, reader, take_text(st, agent, session_id)[0])
                            draw()
                            continue
                        return submit()
                    if kind == "keep":
                        _RESIZE_DRAFT = _resize_draft(st)
                        _RESTORE_VIM = st.vim
                        return finish(value)
                    if kind == "finish":
                        return finish(value)
                    if kind == "ui" and value == "redraw":   # Ctrl+L: draw it all again, input and conversation kept
                        _RESIZE_DRAFT = _resize_draft(st)
                        _RESTORE_VIM = st.vim
                        global _REDRAW_NOTE
                        _REDRAW_NOTE = "Redrawn"
                        return (RESIZE_REDRAW, changed_mode(), 0)
                    if kind == "raise":
                        frame.clear()
                        raise value
                    plat.set_mouse_reporting(False)    # editor / finder / suspend own the terminal
                    frame = _run_ui_action(value, st, frame)
                    draw(measure=True)
                    continue
                draw()
    finally:
        plat.set_mouse_reporting(False)                # never leave mouse reporting on for a turn / shell / exit
        _ACTIVE_EDITOR = None


RESIZE_REDRAW = "__RESIZE_REDRAW__"
# (text, cursor, paste chips) of the draft handed back for a resize redraw; None when there is none.
_RESIZE_DRAFT: "tuple[str, int, dict[int, str]] | None" = None
_RESTORE_VIM: Any = None      # the vim state (mode, register) to pick up again after a panel closes
_REDRAW_NOTE = ""             # why the screen was redrawn, when not because of the window size


def take_redraw_note() -> str:
    global _REDRAW_NOTE
    note, _REDRAW_NOTE = _REDRAW_NOTE, ""
    return note


def _resize_draft(st: EditorState) -> "tuple[str, int, dict[int, str]] | None":
    return (st.buf, st.pos, dict(st.pastes)) if st.buf else None


class ClickMap:
    """Maps a mouse click above the idle prompt to the transcript entry printed on that row.

    The rows themselves are tagged by :class:`axon.ui.screen_log.RowTags` (fed with all output, so its
    newest rows are the prompt frame's rows above the cursor). Where they are on screen comes from one
    cursor position report (CSI 6n) after the frame is drawn; frames that grow past the bottom of the
    window scroll everything up, which :meth:`update` accounts for without asking again."""

    WHEEL_UP = -1        # target(): open the viewer at the end (scroll back through history)
    _from: tuple[int, int] | None = None     # where the button went down on the prompt (frame row, column)
    _moved = False

    def __init__(self, tags: Any) -> None:
        self.tags = tags
        self.frame_top = 0     # 1-based screen row of the frame's first line (0: unknown -> clicks ignored)
        self._skip = 0         # frame rows above the cursor (already committed in the row model)

    @classmethod
    def for_prompt(cls, agent: Any = None) -> "ClickMap | None":
        try:
            from axon.ui.screen_log import RowTags, click_expand_enabled
        except ImportError:
            return None
        tags = getattr(sys.stdout, "tags", None)
        if not isinstance(tags, RowTags) or not plat.is_interactive():
            return None
        if not click_expand_enabled(getattr(agent, "settings", None)):
            return None
        return cls(tags)

    _misses = 0            # terminals that never answer CSI 6n are not asked again (each try waits 150 ms)

    def measure(self, frame: LiveFrame) -> bool:
        """Locate the frame with a cursor position report; turns mouse reporting on when it works."""
        pos = plat.query_cursor_position(0.15) if ClickMap._misses < 2 else None
        if pos is None:
            ClickMap._misses += 1
            self.frame_top = 0
            plat.set_mouse_reporting(False)
            return False
        ClickMap._misses = 0
        self.frame_top = max(1, pos[0] - frame._cursor_row)
        self._skip = frame._cursor_row
        plat.set_mouse_reporting(True)
        return True

    def update(self, frame: LiveFrame, height: int | None = None) -> None:
        """After a re-render: a taller frame near the bottom scrolled the screen up."""
        if not self.frame_top:
            return
        h = height if height is not None else plat.term_size()[1]
        n = max(1, len(frame._widths))
        if self.frame_top + n - 1 > h:
            self.frame_top = max(1, h - n + 1)
        self._skip = frame._cursor_row

    def in_prompt(self, key: str) -> str:
        """What a press, drag or release on the prompt itself is: a click, a selection, or "" for anything else."""
        ev = plat.parse_mouse(key)
        if ev is None or not self.frame_top or ev.kind.startswith("wheel"):
            return ""
        spot = (ev.y - self.frame_top, ev.x - 1)
        if ev.kind == "press":
            self._from, self._moved = (spot if ev.button == 0 and spot[0] >= 0 else None), False
        elif self._from is not None:
            start, done = self._from, ev.kind == "release"
            self._moved = self._moved or spot != start and not done
            if done:
                self._from = None
            if self._moved:
                return f"{plat.SELECT_PREFIX}{start[0]}:{start[1]}:{spot[0]}:{spot[1]}:{int(done)}"
            if done:
                return f"{plat.CLICK_PREFIX}{spot[0]}:{spot[1]}"
        return ""

    def entry_at(self, y: int, cols: int | None = None) -> int | None:
        """uid of the transcript entry shown on screen row ``y`` (1-based), or None."""
        if not self.frame_top or y >= self.frame_top or y < 1:
            return None
        return self.tags.tag_at(self.frame_top - y, skip=self._skip, cols=cols or plat.term_size()[0])

    def target(self, key: str) -> int | None:
        ev = plat.parse_mouse(key)
        if ev is None or not self.frame_top:
            return None
        if ev.kind == "wheel-up":
            return self.WHEEL_UP
        if ev.kind == "press" and ev.button == 0:
            return self.entry_at(ev.y)
        return None


class PromptMouse(ClickMap):
    """Inline mode: the mouse selects in the prompt while something is typed there. The terminal scrolls and selects
    everything above it, so a turn of the wheel or a press up there gives the mouse back until the next key."""

    def __init__(self) -> None:
        super().__init__(None)
        self.away = False
        self._asked: int | None = None           # the cursor's row in the frame when the terminal was asked where it is

    @classmethod
    def for_prompt(cls, agent: Any = None) -> "PromptMouse | None":
        from axon.ui.fullscreen import unsupported          # no mouse, a screen reader, a dumb or tiny terminal
        return None if unsupported() else cls()

    def follow(self, frame: LiveFrame, typed: bool, measure: bool = False) -> None:
        """After each drawing of the prompt."""
        if not typed or self.away:
            self.frame_top, self._asked = 0, None
            plat.set_mouse_reporting(False)
        elif measure or not self.frame_top and self._asked is None:
            self.frame_top, self._asked = 0, frame._cursor_row
            plat.ask_cursor_position()
        else:
            self.update(frame)

    def located(self, key: str, frame: LiveFrame) -> None:
        """The terminal's answer (platform.CPR_PREFIX): from now on the mouse is ours."""
        pos = plat.parse_cpr(key)
        if pos is not None and self._asked is not None:
            self.frame_top, self._asked = max(1, pos[0] - self._asked), None
            self.update(frame)
            plat.set_mouse_reporting(True)

    def key(self, key: str) -> str:
        """What a mouse event is for the prompt: a click, a selection, or "" for nothing."""
        ev = plat.parse_mouse(key)
        if ev is not None and self.frame_top and (ev.kind.startswith("wheel") or ev.kind == "press" and ev.y < self.frame_top):
            self.away, self._from = True, None
            return ""
        return self.in_prompt(key)


def _open_transcript_from_prompt(agent: Any, target: int) -> None:
    """Open the full-screen transcript over the prompt (alternate screen: the prompt and the draft
    stay exactly as they were)."""
    try:
        from axon.ui.transcript_view import open_transcript_viewer
        if target == ClickMap.WHEEL_UP:
            open_transcript_viewer(agent)
        else:
            open_transcript_viewer(agent, focus=target, expand=True)
    except Exception:
        pass


def _inbox_waiting() -> bool:
    from axon.ui.repl_inbox import INBOX
    return INBOX.active and INBOX.has_pending()


def _loop_wake_event() -> Any:
    """The /loop wake-up event (threading.Event) or None when the commands package is unavailable."""
    try:
        from axon.commands.workspace_cmds import LOOP_WAKE
        return LOOP_WAKE
    except (ImportError, AttributeError):
        return None


def _run_ui_action(name: str, st: EditorState, frame: LiveFrame) -> LiveFrame:
    """Actions that leave the prompt frame (editor, finder, redraw, suspend). Returns a new frame."""
    if name == "editor":
        frame.clear()
        edited = _edit_externally(st.buf, _last_reply_context())
        if edited is None:
            st.notice = f"could not start editor ({' '.join(plat.editor_command())}); set $EDITOR"
        else:
            st._snapshot()
            st.set_text(edited)
            st._changed()
        return LiveFrame()
    if name == "pasteedit":
        frame.clear()
        m = st.chip_at_cursor()
        if m is not None:
            _edit_chip(st, int(m.group(1)))
        return LiveFrame()
    if name == "finder":
        frame.clear()
        from axon.ui.fuzzy_picker import run_fuzzy_file_finder
        chosen = run_fuzzy_file_finder(st.cwd)
        if chosen:
            st.insert(f"@{chosen} ")
        return LiveFrame()
    if name == "suspend" and not plat.IS_WINDOWS and hasattr(signal, "SIGTSTP"):
        frame.clear()
        with plat.cooked_terminal():
            os.kill(os.getpid(), signal.SIGTSTP)
        return LiveFrame()
    return frame


def _edit_chip(st: EditorState, n: int) -> None:
    """Open chip *n*'s full text in $EDITOR; the edited text replaces the paste and the chip's line count follows."""
    old = st.pastes.get(n)
    if old is None:
        return
    edited = _edit_externally(old)
    if edited is None:
        st.notice = f"could not start editor ({' '.join(plat.editor_command())}); set $EDITOR"
        return
    if edited == old:
        return
    old_chip = st._chip_text(n)
    st.pastes[n] = edited
    _save_paste(edited, replaces=old)
    st._snapshot()
    st.buf = st.buf.replace(old_chip, st._chip_text(n), 1)
    st.pos = min(st.pos, len(st.buf))
    st._changed()


def _echo_submitted(text: str, chrome: PromptChrome) -> None:
    sys.stdout.write(format_user_prompt_banner(text, subagent_label=chrome.subagent_label,
                                               is_bash=text.startswith("!")) + "\n\n")
    sys.stdout.flush()
