"""
Write, Edit and MultiEdit: atomic, encoding- and line-ending-preserving file changes
guarded by the read-before-edit invariant and checkpointed for /rewind.
"""
from __future__ import annotations

import difflib
import re
import stat
from pathlib import Path
from typing import Any, ClassVar

from axon import envvars
from axon.agent.filechanges import diff_counts
from axon.agent.state import path_lock
from axon.errors import StaleFileError, ToolError
from axon.tools.base import (
    Tool, ToolContext, bool_arg, capture_checkpoint, default_summary, display_path, human_size, missing_hint, plural, resolve_path,
)
from axon.tools.textio import (
    TextFile,
    atomic_write_text,
    normalize_newlines,
    read_text_file,
    reencoding_note,
)


def _is_utf8(p: Path) -> bool:
    try:
        p.read_bytes().decode("utf-8")
        return True
    except (OSError, UnicodeDecodeError):
        return False


def _atomic_write(target: Path, content: str) -> None:
    """Back-compat helper: atomic UTF-8 write of `content` exactly as given (no newline translation)."""
    atomic_write_text(target, content, encoding="utf-8", newline="")


def _save(p: Path, text: str, encoding: str, newline: str) -> None:
    try:
        atomic_write_text(p, text, encoding=encoding, newline=newline)
    except OSError as e:        # read-only folder, full disk, a file where a folder should be, a name that is too long
        why = "part of the path is a file, not a folder" if isinstance(e, (FileExistsError, NotADirectoryError)) else e.strerror or e
        raise ToolError(f"Could not write {p}: {why}. Nothing was changed.") from e


def check_perforce(p: Path, raw_path: Any) -> None:
    """AXON_PERFORCE_MODE: Perforce clears the owner-write bit on synced files until ``p4 edit`` opens them."""
    if envvars.on("AXON_PERFORCE_MODE") and p.exists() and not (p.stat().st_mode & stat.S_IWUSR):
        raise ToolError(f"{raw_path} is read-only under Perforce. Run `p4 edit {p}` first, then retry.")


def _load_for_edit(p: Path, raw_path: str, ctx: ToolContext, allow_changed: bool = False) -> TextFile:
    if not p.exists():
        raise ToolError(f"Cannot edit {raw_path}: there is no such file{missing_hint(ctx, p)} Use Write to create a new file.")
    if p.is_dir():
        raise ToolError(f"{raw_path} is a directory, not a file.")
    check_perforce(p, raw_path)
    if not allow_changed:
        ctx.file_state.check_writable(p)
    return read_text_file(p)


def _guard_memory(p: Path, text: str, ctx: ToolContext) -> tuple[str, str]:
    """Memory files keep the version being replaced, and never store secrets. Returns (text, note for the model)."""
    from axon.features.memory_files import guard_write
    from axon.session.guide import chat_id
    guarded, notes = guard_write(Path(ctx.workspace), p, text, chat_id(ctx.agent))
    return guarded, f"\n{' '.join(notes)}" if notes else ""


def _write_back(p: Path, text: str, tf: TextFile, ctx: ToolContext) -> str:
    """Save an edited file. Returns a note for the model when a memory file's text was changed on the way."""
    text, note = _guard_memory(p, text, ctx)
    try:
        _save(p, text, tf.encoding, tf.newline)
    except UnicodeEncodeError:
        raise ToolError("The new text contains lone surrogate characters that cannot be encoded; remove them.") from None
    return note


def _prepare(tf: TextFile, s: str) -> str:
    """Bring a model-supplied snippet into the same newline form as tf.text."""
    return normalize_newlines(s) if tf.newline in ("\n", "\r\n") else s


def _unescaped(s: str) -> str:
    return s.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\'", "'")


def _whitespace_difference(lines: list[str], wanted: list[str]) -> str:
    """Names the first line that differs when *wanted* is in the file except for spaces and tabs."""
    want = [w.strip() for w in wanted]
    have = [ln.strip() for ln in lines]
    for i in range(len(lines) - len(wanted) + 1):
        if have[i] == want[0] and have[i:i + len(want)] == want:
            k = next((k for k, w in enumerate(wanted) if lines[i + k].rstrip("\r") != w), None)
            if k is not None:
                return (f" It differs only in spaces or tabs: line {i + k + 1} of the file is {lines[i + k][:120]!r}, "
                        f"old_string has {wanted[k][:120]!r}.")
    return ""


def _not_found_hint(text: str, old: str) -> str:
    """Explain why an exact match failed: whitespace/indent differences or line-number prefixes."""
    first = next((ln for ln in old.split("\n") if ln.strip()), "").strip()
    if first and "→" in first[:10] and first.split("→", 1)[0].strip().isdigit():
        return " old_string seems to include Read's line-number prefix (\"   12→\"); remove it."
    if not first:
        return ""
    lines = text.split("\n")
    differs = _whitespace_difference(lines, old.split("\n"))
    if differs:
        return differs
    for idx, ln in enumerate(lines, 1):
        if ln.strip() == first:
            return (
                f" A line matching the first line of old_string ignoring whitespace exists at line {idx}: "
                f"{ln.strip()[:80]!r}. Check indentation/tabs and trailing spaces."
            )
    if "\\" in old and _unescaped(old) in text:
        return (" old_string is escaped once too often: it holds \\n or \\\" as two characters where the file has a real line "
                "break or quote. Send the plain text.")
    collapsed_old = " ".join(old.split())
    if collapsed_old and collapsed_old in " ".join(text.split()):
        return " The text exists with different whitespace/line breaks. Copy it exactly from a fresh Read."
    return " Re-read the file to get the exact current text."


def _match_lines(text: str, needle: str) -> list[int]:
    lines, pos, start = [], 0, 0
    while True:
        i = text.find(needle, start)
        if i < 0:
            return lines
        lines.append(text.count("\n", 0, i) + 1)
        start = i + max(1, len(needle))
        pos += 1
        if pos >= 10:
            return lines


# Typographic quotes as their ASCII forms. One character for one, so positions do not move.
_QUOTES = str.maketrans("\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f", "''''\"\"\"\"")
_TRAILING_WS = re.compile(r"[ \t]+(?=\r?\n)|\r(?=\n)")      # also the CR of a CRLF line in a file that mixes line endings


def _plain(s: str, at_end: bool) -> tuple[str, list[int]]:
    """*s* with straight quotes and no whitespace before a line end (``at_end``: nor before the end of *s*),
    and for every remaining character its position in *s*."""
    cut = [m.span() for m in _TRAILING_WS.finditer(s)]
    if at_end and len(s.rstrip(" \t")) < len(s):
        cut.append((len(s.rstrip(" \t")), len(s)))
    where: list[int] = []
    last = 0
    for a, b in cut:
        where.extend(range(last, a))
        last = b
    where.extend(range(last, len(s)))
    table = s.translate(_QUOTES)
    return "".join(table[i] for i in where), where


def _tolerant_spans(text: str, old: str) -> list[tuple[int, int]]:
    """Where *old* is in *text* when quote style and trailing whitespace are ignored, as (start, end) in *text*."""
    hay, where = _plain(text, True)
    needle = _plain(old, False)[0]
    if not needle.strip():
        return []
    spans: list[tuple[int, int]] = []
    i = hay.find(needle)
    while i >= 0 and len(spans) < 10:
        j = i + len(needle)
        end = where[j - 1] + 1
        if not needle.endswith("\n") and (j == len(hay) or hay[j] in "\r\n"):   # the match ends its line
            end = where[j] if j < len(hay) else len(text)
        spans.append((where[i], end))
        i = hay.find(needle, i + 1)
    return spans


_QUOTE_CHARS = frozenset("'\"\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f")


def _loose_replacement(found: str, old: str, new: str, label: str) -> str:
    """What replaces *found*: *new*, with the leading and trailing lines it shares with *old* left as the file has them.
    When the quotes differ, *new* is written in the file's straight quotes, or refused where the file's are curly."""
    theirs = [c for c in found if c in _QUOTE_CHARS]
    other_quotes = theirs != [c for c in old if c in _QUOTE_CHARS]
    if other_quotes and all(c in "'\"" for c in theirs):
        old, new, other_quotes = old.translate(_QUOTES), new.translate(_QUOTES), False
    f, o, n = found.split("\n"), old.split("\n"), new.split("\n")
    head = 0
    while head < min(len(o), len(n)) and o[head] == n[head]:
        head += 1
    tail = 0
    while tail < min(len(o), len(n)) - head and o[-1 - tail] == n[-1 - tail]:
        tail += 1
    written = n[head:len(n) - tail]
    if "\r\n" in found:                       # a file that mixes line endings: these lines end as the replaced ones did
        ends = [True] * len(written)
        if written and not tail:
            ends[-1] = f[-1].endswith("\r")
        written = [w + "\r" if cr and not w.endswith("\r") else w for w, cr in zip(written, ends)]
    if other_quotes and any(c in _QUOTE_CHARS for line in written for c in line):
        raise ToolError(f"{label}: the file has curly quotes where 'old_string' does not, so the quotes to write are unclear. "
                        f"Nothing was changed; copy the exact text from a fresh Read.")
    return "\n".join(f[:head] + written + f[len(f) - tail:])


def _added_already(text: str, old: str, new: str) -> bool:
    """*new* wraps *old* in more text, and every *old* in the file already has that text around it."""
    if old not in new or len(new.replace(old, "", 1).strip()) < 4:
        return False
    offsets = [k for k in range(len(new) - len(old) + 1) if new.startswith(old, k)]
    i = text.find(old)
    while i >= 0:
        if not any(i >= k and text.startswith(new, i - k) for k in offsets):
            return False
        i = text.find(old, i + 1)
    return True


def _present_hint(text: str, new: str) -> str:
    """Says where *new* already is. That is not proof that the edit was made, so it is only ever part of an error."""
    at = text.find(new)
    if len(new.strip()) < 4 or at < 0:
        return ""
    line = text.count("\n", 0, at) + 1
    return f" 'new_string' is already present at line {line}; read the file to check."


def _closest_lines(text: str, old: str) -> str:
    """The part of the file that looks most like *old*, with line numbers; "" when nothing is close."""
    wanted = [ln.strip() for ln in old.split("\n")]
    first = next((i for i, ln in enumerate(wanted) if ln), None)
    lines = text.split("\n")
    if first is None or len(lines) > 20_000:
        return ""
    stripped = [ln.strip()[:200] for ln in lines]
    best = difflib.get_close_matches(wanted[first][:200], stripped, n=1, cutoff=0.6)
    if not best:
        return ""
    start = max(0, stripped.index(best[0]) - first)
    shown = lines[start:start + min(len(wanted), 8)]
    return "\nClosest lines in the file:\n" + "\n".join(f"{start + i + 1}| {ln[:160]}" for i, ln in enumerate(shown))


def _apply_edit(text: str, old: str, new: str, replace_all: bool, label: str, rel: str,
                allow_noop: bool = False, tolerant: bool = True, loose: list[int] | None = None) -> tuple[str, int]:
    """``tolerant``: a miss may still match one single place that differs only in quote style or trailing
    whitespace; that place's line number is then added to ``loose``."""
    if old == "":
        raise ToolError(f"{label}: 'old_string' must not be empty. Use Write to create or overwrite files.")
    if old == new and not allow_noop:
        raise ToolError(f"{label}: 'old_string' and 'new_string' are identical; nothing to change.")
    count = text.count(old)
    if count == 0:
        spans = _tolerant_spans(text, old) if tolerant else []
        if len(spans) > 1:
            at = ", ".join(str(text.count("\n", 0, a) + 1) for a, _ in spans)
            raise ToolError(f"{label}: 'old_string' was not found exactly in {rel}, and ignoring quote style and trailing "
                            f"whitespace it matches {len(spans)} places (lines {at}). Nothing was changed; copy the exact "
                            f"text of the one you mean.")
        if spans:
            a, b = spans[0]
            changed = text[:a] + _loose_replacement(text[a:b], old, new, label) + text[b:]
            if changed == text:
                raise ToolError(f"{label}: this would change nothing in {rel}.{_present_hint(text, new.translate(_QUOTES))}")
            if loose is not None:
                loose.append(text.count("\n", 0, a) + 1)
            return changed, 1
        hint = _not_found_hint(text, old)
        if "line-number prefix" not in hint:
            hint += _closest_lines(text, old)
        if old != new:
            hint = _present_hint(text, new) + hint
        raise ToolError(f"{label}: 'old_string' was not found in {rel}.{hint}")
    if old != new and _added_already(text, old, new):
        raise ToolError(f"{label}: nothing was changed in {rel}.{_present_hint(text, new)}")
    if count > 1 and not replace_all:
        at = ", ".join(str(n) for n in _match_lines(text, old))
        raise ToolError(
            f"{label}: 'old_string' appears {count} times in {rel} (lines {at}). "
            f"Include more surrounding context to make it unique, or set replace_all=true."
        )
    return (text.replace(old, new) if replace_all else text.replace(old, new, 1)), count


def _loose_note(lines: list[int]) -> str:
    if not lines:
        return ""
    return (f" Note: old_string did not match exactly; matched at line {', '.join(map(str, lines))} ignoring quote style "
            f"and whitespace at line ends.")


def _summarize_change(before: str, after: str) -> str:
    b, a = before.count("\n"), after.count("\n")
    delta = a - b
    return f"{'+' if delta >= 0 else ''}{delta} lines"


class WriteTool(Tool):
    name: ClassVar[str] = "Write"
    description: ClassVar[str] = (
        "Create a new file or completely overwrite an existing one (parent directories are created). "
        "Overwriting requires that you Read the file first in this session. Prefer Edit/MultiEdit for changes to "
        "existing files — they are cheaper and safer. Existing files keep their encoding and CRLF/LF line endings."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute or workspace-relative path of the file to write"},
            "content": {"type": "string", "description": "The complete file content"},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = False
    serial: ClassVar[bool | None] = True      # ordering-sensitive: never concurrent with another call
    default_permission: ClassVar[str] = "ask"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        raw_path = args.get("path") or args.get("file_path") or ""
        content = args.get("content")
        if not str(raw_path).strip():
            raise ToolError("Write requires 'path'.")
        if content is None:
            raise ToolError("Write requires 'content' (use an empty string for an empty file).")
        if not isinstance(content, str):
            raise ToolError(f"Write 'content' must be a string, got {type(content).__name__}.")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            raise ToolError("Write 'content' contains lone surrogate characters that cannot be encoded as text; "
                            "remove or replace them.") from None

        p = resolve_path(ctx, raw_path)
        with path_lock(p):
            return self._write(p, raw_path, content, ctx)

    def _write(self, p: Path, raw_path: Any, content: str, ctx: ToolContext) -> str:
        if p.is_dir():
            raise ToolError(f"{raw_path} is a directory, not a file.")
        rel = display_path(p, ctx.workspace)

        existed = p.exists()
        encoding, newline = "utf-8", "\n"
        old_text: str | None = None
        if existed:
            check_perforce(p, raw_path)
            ctx.file_state.check_writable(p)
            if "\ufffd" in content and not _is_utf8(p):
                raise ToolError(f"{raw_path} is not valid UTF-8 and the new content contains U+FFFD, the character Read shows "
                                f"for bytes it cannot decode. Refusing to write back garbled text; keep the original bytes with a "
                                f"shell command, or remove U+FFFD from the content.")
            try:
                tf = read_text_file(p)
                encoding, newline, old_text = tf.encoding, tf.newline or "\n", tf.text
            except ToolError:
                pass  # binary/oversized: overwrite as UTF-8
        capture_checkpoint(ctx, p)

        # Content keeps the model's newlines unless the file was uniformly CRLF.
        text = normalize_newlines(content) if newline == "\r\n" else content
        text, memory_note = _guard_memory(p, text, ctx)
        _save(p, text, encoding, newline if newline == "\r\n" else "")
        ctx.file_state.record_read(p)
        n_lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        if not existed:
            change = f"Created file (+{n_lines})"
        elif old_text is not None:
            added, removed = diff_counts(normalize_newlines(old_text), normalize_newlines(content))
            change = f"Overwrote file (+{added} −{removed})"
        else:
            change = "Overwrote file"
        return (f"Successfully wrote {len(content):,} characters ({n_lines} lines) to {rel}. {change}."
                f"{reencoding_note(text, encoding) if existed else ''}{memory_note}")


    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return default_summary(output, True)
        content = str(args.get("content") or "")
        n = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        verb = "overwrote" if "Overwrote" in output else "created"
        return f"{verb} · {plural(n, 'line')} · {human_size(len(content.encode('utf-8')))}"


def _edit_summary(output: str, is_error: bool) -> str:
    if is_error:
        return default_summary(output, True)
    # Anchor on the counts group: paths may contain parentheses (Next.js "app/(group)/page.tsx") and a
    # re-encoding note may follow the closing parenthesis.
    m = re.search(r"\((\d+ (?:occurrence|replacement)[^()]*)\)", output)
    return m.group(1) if m else default_summary(output, False)


class EditTool(Tool):
    name: ClassVar[str] = "Edit"
    description: ClassVar[str] = (
        "Replace an exact string in a file you have Read this session. old_string must match the file exactly "
        "(including indentation; never include Read's line-number prefix) and must be unique unless "
        "replace_all=true — add surrounding lines to disambiguate. Use replace_all for renaming across the file. "
        "Encoding and CRLF/LF line endings are preserved. For several changes to one file use MultiEdit."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path to edit"},
            "old_string": {"type": "string", "description": "Exact text to replace"},
            "new_string": {"type": "string", "description": "Replacement text (must differ from old_string)"},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
        },
        "required": ["path", "old_string", "new_string"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = False
    serial: ClassVar[bool | None] = True      # ordering-sensitive: never concurrent with another call
    default_permission: ClassVar[str] = "ask"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        raw_path = args.get("path") or args.get("file_path") or ""
        old_str = args.get("old_string")
        new_str = args.get("new_string")
        if not str(raw_path).strip():
            raise ToolError("Edit requires 'path'.")
        if not old_str:
            raise ToolError("Edit needs the text to replace in 'old_string'. To create a file, or fill an empty one, use Write.")
        if new_str is None:
            raise ToolError("Edit requires 'new_string' (use an empty string to delete text).")
        replace_all = bool_arg(args, "replace_all", False)

        p = resolve_path(ctx, raw_path)
        with path_lock(p):
            changed = ctx.file_state.changed_since_read(p)
            tf = _load_for_edit(p, raw_path, ctx, allow_changed=changed)
            rel = display_path(p, ctx.workspace)
            loose: list[int] = []
            try:
                new_text, count = _apply_edit(
                    tf.text, _prepare(tf, str(old_str)), _prepare(tf, str(new_str)), replace_all, "Edit failed", rel,
                    tolerant=not changed, loose=loose,     # a file that changed on disk takes exact matches only
                )
            except ToolError as e:
                if changed:   # a stale old_string, or one that is ambiguous now: only a fresh read can settle it
                    raise StaleFileError(f"{p.name} has changed on disk since you read it. Re-read the file to see the "
                                         f"latest version before editing. ({e})") from e
                raise
            capture_checkpoint(ctx, p)
            memory_note = _write_back(p, new_text, tf, ctx)
            ctx.file_state.record_read(p)
        carries = (" Note: the file also carries changes made since you last read it; re-read it before edits that depend "
                   "on the surrounding content.") if changed else ""
        return (
            f"Successfully applied edit to {rel} ({count} occurrence{'s' if count != 1 else ''} replaced, "
            f"{_summarize_change(tf.text, new_text)}).{reencoding_note(new_text, tf.encoding)}{memory_note}{carries}{_loose_note(loose)}"
        )


    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        return _edit_summary(output, is_error)


class MultiEditTool(Tool):
    name: ClassVar[str] = "MultiEdit"
    description: ClassVar[str] = (
        "Apply several exact-string edits to ONE file atomically: edits run in order, each on the result of the "
        "previous one, and if any edit fails nothing is written. Same matching rules as Edit. Make sure earlier "
        "edits don't change text that later edits need to find."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path to edit"},
            "edits": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "old_string": {"type": "string", "description": "Exact text to replace"},
                        "new_string": {"type": "string", "description": "Replacement text"},
                        "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
                    },
                    "required": ["old_string", "new_string"],
                    "additionalProperties": False,
                },
                "description": "Edits applied sequentially",
            },
        },
        "required": ["path", "edits"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = False
    serial: ClassVar[bool | None] = True      # ordering-sensitive: never concurrent with another call
    default_permission: ClassVar[str] = "ask"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        raw_path = args.get("path") or args.get("file_path") or ""
        edits = args.get("edits") or []
        if not str(raw_path).strip() or not edits:
            raise ToolError("MultiEdit requires 'path' and non-empty 'edits' list.")
        if not isinstance(edits, list) or not all(isinstance(e, dict) for e in edits):
            raise ToolError("MultiEdit 'edits' must be a list of {old_string, new_string, replace_all?} objects.")

        p = resolve_path(ctx, raw_path)
        with path_lock(p):
            return self._edit_locked(p, raw_path, edits, ctx)

    def _edit_locked(self, p: Path, raw_path: Any, edits: list, ctx: ToolContext) -> str:
        tf = _load_for_edit(p, raw_path, ctx)
        rel = display_path(p, ctx.workspace)

        text = tf.text
        total = 0
        loose: list[int] = []
        for idx, ed in enumerate(edits, 1):
            old_s, new_s = ed.get("old_string"), ed.get("new_string")
            if not old_s:
                raise ToolError(f"Edit #{idx} missing 'old_string'. No edits were applied.")
            if new_s is None:
                raise ToolError(f"Edit #{idx} missing 'new_string'. No edits were applied.")
            try:
                text, cnt = _apply_edit(
                    text, _prepare(tf, str(old_s)), _prepare(tf, str(new_s)),
                    bool_arg(ed, "replace_all", False), f"Edit #{idx} failed", rel, allow_noop=True, loose=loose,
                )
            except ToolError as e:
                raise ToolError(f"{e} No edits were applied (MultiEdit is all-or-nothing).") from e
            total += cnt

        capture_checkpoint(ctx, p)
        memory_note = _write_back(p, text, tf, ctx)
        ctx.file_state.record_read(p)
        return (
            f"Successfully applied {len(edits)} edits to {rel} ({total} replacement{'s' if total != 1 else ''}, "
            f"{_summarize_change(tf.text, text)}).{reencoding_note(text, tf.encoding)}{memory_note}{_loose_note(loose)}"
        )

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return default_summary(output, True)
        return f"{plural(len(args.get('edits') or []), 'edit')} · {_edit_summary(output, False)}"
