"""
Patch: apply unified diffs (multi-hunk, multi-file, create/delete) atomically.
Hunks are located by their @@ line numbers, then by searching nearby/elsewhere
for the exact context (tolerating trailing-whitespace differences). Either every
hunk of every file applies, or nothing is written.
"""
from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from axon.agent.state import path_lock
from axon.errors import ToolError
from axon.tools.base import Tool, ToolContext, capture_checkpoint, default_summary, display_path, plural, resolve_path
from axon.tools.textio import atomic_write_text, normalize_newlines, read_text_file

_SECTION_RE = re.compile(r"^\*\*\* (Add File:|Update File:|Delete File:|Move to:)\s*(.+)$")
_HUNK_RE = re.compile(r"^@@+\s*-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s*@@+")


@dataclass
class Hunk:
    old_start: int | None          # 1-based; None when the header had no numbers
    old_count: int | None = None   # length of the old range from the header ("-5,0" = pure insertion after line 5)
    lines: list[tuple[str, str]] = field(default_factory=list)  # (op, text) op in " ", "-", "+"
    anchor: str = ""               # "@@ def f():": the hunk comes after this line
    no_eol_old: bool = False
    no_eol_new: bool = False

    @property
    def old(self) -> list[str]:
        return [t for op, t in self.lines if op in (" ", "-")]

    @property
    def new(self) -> list[str]:
        return [t for op, t in self.lines if op in (" ", "+")]


@dataclass
class FilePatch:
    old_path: str | None
    new_path: str | None
    hunks: list[Hunk] = field(default_factory=list)
    literal: bool = False          # paths of the "*** Update File:" form are never git's a/x and b/x


@dataclass
class _Result:
    """What one file will hold after the patch. ``text`` None: deleted."""
    text: str | None
    encoding: str = "utf-8"
    newline: str = "\n"           # "" = mixed line endings, kept line by line


def _restore(touched: list[Path], originals: dict[Path, tuple[bytes, int] | None], made_dirs: list[Path],
             ctx: ToolContext) -> list[str]:
    """Put every touched file back as it was. Returns the names of those that could not be restored."""
    failed: list[str] = []
    for p in reversed(touched):
        try:
            original = originals[p]
            if original is None:
                p.unlink(missing_ok=True)
                ctx.file_state.invalidate(p)
                continue
            data, mode = original
            if not p.exists() or p.read_bytes() != data:
                p.write_bytes(data)
                p.chmod(mode)
            ctx.file_state.record_read(p)
        except OSError:
            failed.append(display_path(p, ctx.workspace))
    for d in sorted(set(made_dirs), key=lambda d: len(d.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass  # not empty, or never created
    return failed


def _clean_path(p: str) -> str | None:
    p = p.strip().split("\t")[0].strip()
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1]
    return None if p == "/dev/null" else p


def _drop_git_prefix(ctx: ToolContext, raw: str | None) -> str | None:
    """``a/x.py`` / ``b/x.py`` from `git diff` name ``x.py``. The prefix stays only when that path really
    exists (a directory called ``a``) and the unprefixed one does not."""
    if raw is None or not raw.startswith(("a/", "b/")):
        return raw
    try:
        if resolve_path(ctx, raw).exists() and not resolve_path(ctx, raw[2:]).exists():
            return raw
    except ToolError:
        pass
    return raw[2:]


def parse_patch(text: str) -> list[FilePatch]:
    lines = normalize_newlines(text).split("\n")
    files: list[FilePatch] = []
    cur: FilePatch | None = None
    hunk: Hunk | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        section = _SECTION_RE.match(line)
        if section:
            what, name = section.group(1), _clean_path(section.group(2))
            hunk = None
            if what == "Move to:" and cur is not None:
                cur.new_path = name
            else:
                cur = FilePatch(None if what == "Add File:" else name, None if what == "Delete File:" else name, literal=True)
                files.append(cur)
                if what == "Add File:":
                    hunk = Hunk(None)
                    cur.hunks.append(hunk)
            i += 1
            continue
        if line.startswith("*** "):                # Begin Patch, End Patch, End of File
            hunk = None if "File" not in line else hunk
            i += 1
            continue
        if hunk is None and cur is not None and cur.literal and not cur.hunks and line[:1] in ("+", "-", " "):
            hunk = Hunk(None)                      # the first "@@" may be left out
            cur.hunks.append(hunk)
        if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            cur = FilePatch(_clean_path(line[4:]), _clean_path(lines[i + 1][4:]))
            files.append(cur)
            hunk = None
            i += 2
            continue
        if line.startswith(("diff --git", "index ", "new file mode", "deleted file mode", "similarity index",
                            "rename from", "rename to", "old mode", "new mode")):
            i += 1
            continue
        if line.startswith("@@"):
            if cur is None:
                cur = FilePatch(None, None)
                files.append(cur)
            m = _HUNK_RE.match(line)
            hunk = Hunk(int(m.group(1)) if m else None,
                        (int(m.group(2)) if m.group(2) is not None else 1) if m else None,
                        anchor="" if m else line.strip("@ \t"))
            cur.hunks.append(hunk)
            i += 1
            continue
        if hunk is not None:
            if line.startswith("\\"):
                # "\ No newline at end of file" applies to the preceding line.
                if hunk.lines:
                    op = hunk.lines[-1][0]
                    if op in (" ", "-"):
                        hunk.no_eol_old = True
                    if op in (" ", "+"):
                        hunk.no_eol_new = True
            elif line.startswith(("+", "-", " ")):
                hunk.lines.append((line[0], line[1:]))
            elif line == "":
                # Blank context line whose leading space was stripped by an editor/model.
                if i == len(lines) - 1:
                    break
                hunk.lines.append((" ", ""))
            else:
                hunk = None  # garbage between hunks
        i += 1
    for fp in files:
        for h in fp.hunks:
            while h.lines and h.lines[-1] == (" ", ""):
                h.lines.pop()  # trailing blank lines produced by text splitting
    return [f for f in files if f.hunks or f.old_path != f.new_path]


def _find(hay: list[str], needle: list[str], expected: int, used_until: int) -> int | None:
    """Locate `needle` in `hay` at or after `used_until`, preferring positions closest to
    `expected`; exact match first, then ignoring trailing whitespace."""
    if not needle:
        return max(min(expected, len(hay)), used_until)
    n = len(needle)
    last = len(hay) - n
    if last < used_until:
        return None
    expected = min(max(expected, used_until), last)
    order = sorted(range(used_until, last + 1), key=lambda pos: abs(pos - expected))
    for pos in order:
        if hay[pos : pos + n] == needle:
            return pos
    stripped = [t.rstrip() for t in needle]
    for pos in order:
        if [s.rstrip() for s in hay[pos : pos + n]] == stripped:
            return pos
    return None


def _with_own_endings(h: Hunk, lines: list[str], pos: int) -> list[str]:
    """The hunk's new lines for a mixed CRLF/LF file: context lines are the file's own lines, added lines
    copy the ending of the line before them."""
    out: list[str] = []
    j = pos
    for op, text in h.lines:
        if op == "-":
            j += 1
        elif op == " ":
            out.append(lines[j])
            j += 1
        else:
            prev = out[-1] if out else (lines[pos - 1] if pos else "")
            out.append(text + ("\r" if prev.endswith("\r") else ""))
    return out


def apply_hunks(text: str, hunks: list[Hunk], label: str, keep_cr: bool = False) -> str:
    """``keep_cr``: ``text`` mixes CRLF and LF. Lines keep their own trailing "\\r" (matching ignores it), and
    an added line takes the ending of the line before it."""
    final_nl = text.endswith("\n") or text == ""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    offset = 0
    used_until = 0
    for idx, h in enumerate(hunks, 1):
        old, new = h.old, h.new
        if h.old_start is None:
            at = next((k for k in range(used_until, len(lines)) if h.anchor and lines[k].strip() == h.anchor), None)
            if h.anchor and at is None and not old:
                raise ToolError(f"Patch hunk #{idx} for {label} does not apply: the line '{h.anchor[:120]}' was not found.")
            expected = at + 1 if at is not None else used_until if old else len(lines)
            used_until = max(used_until, expected if at is not None and _find(lines, old, expected, expected) is not None else 0)
        elif h.old_count == 0 and not old:
            # "@@ -N,0 +M,k @@" inserts *after* old line N (diff -U0 style), not before it.
            expected = max(0, h.old_start + offset)
        else:
            expected = max(0, h.old_start - 1 + offset) if h.old_start > 0 else 0
        pos = _find(lines, old, expected, used_until)
        if pos is None:
            preview = "\n".join(("-" if op == "-" else " ") + t for op, t in h.lines if op != "+")[:400]
            raise ToolError(
                f"Patch hunk #{idx} for {label} does not apply: its context/removed lines were not found"
                f"{f' near line {h.old_start}' if h.old_start else ''}. Re-read the file and regenerate the patch "
                f"(or use Edit). Expected:\n{preview}"
            )
        if keep_cr:
            new = _with_own_endings(h, lines, pos)
        lines[pos : pos + len(old)] = new
        offset += len(new) - len(old)
        used_until = pos + len(new)
        if used_until >= len(lines) and (h.no_eol_new or h.no_eol_old):
            final_nl = not h.no_eol_new
    out = "\n".join(lines)
    if lines and final_nl:
        out += "\n"
    return out


class PatchTool(Tool):
    name: ClassVar[str] = "Patch"
    description: ClassVar[str] = (
        "Apply a unified diff (as produced by `git diff` / `diff -u`) to one or more files atomically. Supports "
        "multiple hunks and files, new files (--- /dev/null) and deletions (+++ /dev/null). Hunks are anchored by "
        "their @@ line numbers and context lines, which must match the current file (Read it first). Use this for "
        "large multi-location changes; for small replacements Edit/MultiEdit are more reliable. `path` is only "
        "needed when the patch has no ---/+++ headers. The '*** Begin Patch' / '*** Update File: x' form works too."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "patch": {"type": "string", "description": "Unified diff text"},
            "path": {"type": "string", "description": "Target file when the diff has no ---/+++ headers (or to override a single-file patch)"},
        },
        "required": ["patch"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = False
    serial: ClassVar[bool | None] = True      # ordering-sensitive: never concurrent with another call
    default_permission: ClassVar[str] = "ask"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        patch_text = args.get("patch") or args.get("diff") or ""
        raw_path = str(args.get("path") or "").strip()
        if not str(patch_text).strip():
            raise ToolError("Patch requires a non-empty 'patch' argument.")
        files = parse_patch(str(patch_text))
        if not files:
            raise ToolError("No hunks found in patch. Expected a unified diff ('--- a/x', '+++ b/x', '@@ -a,b +c,d @@'), or the "
                            "'*** Begin Patch' / '*** Update File: x' form.")
        for fp in files:
            if fp.literal:
                continue
            old, new = fp.old_path, fp.new_path
            fp.old_path, fp.new_path = _drop_git_prefix(ctx, old), _drop_git_prefix(ctx, new)
            if old and new and fp.old_path == old != fp.new_path and old[2:] == new[2:]:
                fp.new_path = fp.old_path       # a real directory "a": both headers name that same file
        if raw_path:
            if len(files) > 1:
                raise ToolError("'path' can only be used with a single-file patch; this patch touches several files.")
            fp = files[0]
            if fp.new_path is None and fp.old_path is None:  # headerless hunks: modify `path`
                fp.old_path = fp.new_path = raw_path
            elif fp.new_path is None:
                fp.old_path = raw_path
            else:
                fp.new_path = raw_path
                if fp.old_path is not None:
                    fp.old_path = raw_path

        # Every file any section names is locked (the same locks Edit and Write hold), in one fixed order so that
        # two calls cannot deadlock.
        named = {resolve_path(ctx, raw) for fp in files for raw in (fp.old_path, fp.new_path) if raw}
        locks = [path_lock(p) for p in sorted(named, key=lambda p: os.path.normcase(str(p)))]
        for lock in locks:
            lock.acquire()
        try:
            done = self._write(self._plan(files, ctx), ctx)
        finally:
            for lock in reversed(locks):
                lock.release()
        n_hunks = sum(len(f.hunks) for f in files)
        return f"Successfully applied patch ({n_hunks} hunk{'s' if n_hunks != 1 else ''}): " + ", ".join(done) + "."

    @staticmethod
    def _plan(files: list[FilePatch], ctx: ToolContext) -> dict[Path, _Result]:
        """Phase 1: compute the final state of every touched file in memory. A later section for a file starts
        from the result of the earlier ones."""
        results: dict[Path, _Result] = {}

        def exists(p: Path) -> bool:
            return results[p].text is not None if p in results else p.exists()

        for fp in files:
            target_raw = fp.new_path or fp.old_path
            if not target_raw:
                raise ToolError("Patch has hunks without a file header; pass 'path'.")
            p = resolve_path(ctx, target_raw)
            label = display_path(p, ctx.workspace)
            if fp.new_path is None:  # deletion
                if not exists(p):
                    raise ToolError(f"Cannot delete {label}: file does not exist.")
                if p not in results:
                    ctx.file_state.check_writable(p)
                results[p] = _Result(None)
                continue
            if fp.old_path is None:  # creation
                if exists(p):
                    raise ToolError(
                        f"Cannot create {label}: the file already exists. Read it and patch it with "
                        f"'--- a/{fp.new_path}' headers (or use Write/Edit)."
                    )
                body = "\n".join(t for h in fp.hunks for op, t in h.lines if op == "+")
                if fp.hunks and not fp.hunks[-1].no_eol_new:
                    body += "\n"
                results[p] = _Result(body)
                continue
            src_path = resolve_path(ctx, fp.old_path) if fp.old_path and fp.old_path != fp.new_path else None
            if src_path == p:
                src_path = None
            renaming = src_path is not None and exists(src_path) and not exists(p)
            source = src_path if renaming else p
            if not exists(source):
                raise ToolError(f"Cannot patch non-existent file: {display_path(source, ctx.workspace)}")
            if source in results:
                before = results[source]
            else:
                ctx.file_state.check_writable(source)
                tf = read_text_file(source)  # a rename (--- a/old +++ b/new) patches old's content into new
                before = _Result(tf.text, tf.encoding, tf.newline)
            text = apply_hunks(before.text or "", fp.hunks, label, keep_cr=not before.newline)     # "" = mixed endings
            results[p] = _Result(text, before.encoding, before.newline)
            if src_path is not None and exists(src_path):
                if src_path not in results:
                    ctx.file_state.check_writable(src_path)
                results[src_path] = _Result(None)  # rename
        return results

    @staticmethod
    def _write(results: dict[Path, _Result], ctx: ToolContext) -> list[str]:
        """Phase 2: write every file, or put all of them back."""
        originals: dict[Path, tuple[bytes, int] | None] = {}
        for p in results:
            try:
                originals[p] = (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) if p.exists() else None
            except OSError as e:
                raise ToolError(f"Cannot read {display_path(p, ctx.workspace)}: {e}. No files were changed.") from e
        done: list[str] = []
        touched: list[Path] = []
        made_dirs: list[Path] = []
        label = ""
        try:
            for p, r in results.items():
                label = display_path(p, ctx.workspace)
                existed = originals[p] is not None
                if r.text is None and not existed:
                    continue  # created and deleted again by the same patch
                capture_checkpoint(ctx, p)
                made_dirs += [d for d in p.parents if not d.exists()]
                touched.append(p)
                if r.text is None:
                    p.unlink()
                    ctx.file_state.invalidate(p)
                    done.append(f"deleted {label}")
                else:
                    atomic_write_text(p, r.text, encoding=r.encoding, newline=r.newline or "\n")
                    ctx.file_state.record_read(p)
                    done.append(f"{'patched' if existed else 'created'} {label}")
        except BaseException as e:  # Esc included: a half-applied patch must not stay behind
            failed = _restore(touched, originals, made_dirs, ctx)
            if not isinstance(e, Exception):
                raise
            state = (f"These files could not be restored: {', '.join(failed)}. Check them." if failed
                     else "No files were changed.")
            raise ToolError(f"Patch could not write {label}: {e}. {state}") from e
        return done

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return default_summary(output, True)
        m = re.search(r"\((\d+) hunks?\): (.*)\.$", output.strip())
        if not m:
            return default_summary(output, False)
        n_files = len(re.findall(r"(?:^|, )(?:patched|created|deleted) ", m.group(2)))   # a file name may hold a comma
        return f"{plural(int(m.group(1)), 'hunk')} · {plural(n_files, 'file')}"
