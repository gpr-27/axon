"""
Search tools: Glob (mtime-sorted file matching), Grep (ripgrep with a pure-Python
fallback) and Ls (directory listing / tree). All output paths use forward slashes.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import unicodedata
import warnings
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, ClassVar, Iterable

from axon import childenv, envvars
from axon.errors import ToolError
from axon.tools._files import HEAVY_DIRS, JUNK_FILES, glob_to_regex, iter_files, literal_brackets
from axon.tools.base import (
    Tool, ToolContext, bool_arg, cap_text, default_summary, display_path, int_arg, missing_hint, output_cap, plural, resolve_path,
)
from axon.tools.textio import is_binary_bytes, decode_bytes

def search_timeout() -> int:
    """Glob and Grep timeout: AXON_GLOB_TIMEOUT_SECONDS, else 20 seconds (60 on WSL)."""
    val = envvars.integer("AXON_GLOB_TIMEOUT_SECONDS")
    if val and val > 0:
        return val
    return 60 if os.environ.get("WSL_DISTRO_NAME") else 20


MAX_GREP_FILE_BYTES = 10 * 1024 * 1024

# ripgrep --type names → extensions, used by the Python fallback.
TYPE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "py": (".py", ".pyi"), "python": (".py", ".pyi"),
    "js": (".js", ".mjs", ".cjs", ".jsx"), "ts": (".ts", ".tsx", ".mts", ".cts"),
    "typescript": (".ts", ".tsx"), "go": (".go",), "rust": (".rs",), "rs": (".rs",),
    "java": (".java",), "kotlin": (".kt", ".kts"), "c": (".c", ".h"),
    "cpp": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"), "cs": (".cs",), "csharp": (".cs",),
    "rb": (".rb",), "ruby": (".rb",), "php": (".php",), "swift": (".swift",), "scala": (".scala",),
    "sh": (".sh", ".bash", ".zsh"), "ps": (".ps1", ".psm1"), "powershell": (".ps1", ".psm1"),
    "md": (".md", ".markdown"), "markdown": (".md", ".markdown"), "json": (".json",),
    "yaml": (".yaml", ".yml"), "toml": (".toml",), "html": (".html", ".htm"), "css": (".css", ".scss", ".sass", ".less"),
    "sql": (".sql",), "xml": (".xml",), "lua": (".lua",), "dart": (".dart",), "vue": (".vue",), "svelte": (".svelte",),
    "txt": (".txt",), "tsx": (".tsx",), "jsx": (".jsx",), "javascript": (".js", ".mjs", ".cjs", ".jsx"), "yml": (".yaml", ".yml"),
    "golang": (".go",), "bash": (".sh", ".bash"), "shell": (".sh", ".bash", ".zsh"), "text": (".txt",), "c++": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"),
}


def _nfc(text: str) -> str:
    """macOS may store é as e plus an accent; a pattern has it as one character."""
    return text if text.isascii() else unicodedata.normalize("NFC", text)


def _where(d: Path, workspace: Path) -> str:
    shown = display_path(d, workspace)
    return "the project folder" if shown == "." else shown


def _split_globs(text: str) -> list[str]:
    """``*.ts, *.tsx`` and ``*.ts *.tsx`` are two globs; a comma inside {a,b} is not a separator. A name in
    [brackets] is also looked for as it is written."""
    parts = [p.strip() for p in re.split(r",(?![^{]*\})", text) if p.strip()]
    if len(parts) == 1 and len(words := text.split()) > 1 and all("*" in w for w in words):
        parts = words
    return parts + [literal_brackets(p) for p in parts if "[" in p]


# POSIX classes ripgrep knows and Python's re does not.
_POSIX_CLASSES = {"alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z", "space": r"\s", "word": r"\w",
                  "xdigit": "0-9a-fA-F", "punct": r"!-/:-@\[-`{-~", "blank": r" \t"}


def find_rg() -> str | None:
    """Locate ripgrep (rg / rg.exe on PATH, or Axon's own ~/.axon/bin)."""
    found = shutil.which("rg")
    if found:
        return found
    if envvars.off("USE_BUILTIN_RIPGREP"):   # system-installed rg only, not the copy Axon keeps
        return None
    exe = "rg.exe" if os.name == "nt" else "rg"
    from axon.storage import axon_home
    cand = axon_home() / "bin" / exe
    return str(cand) if cand.is_file() else None


def _norm(line: str) -> str:
    """Normalise rg output paths: strip ./ prefix, backslashes → forward slashes on Windows."""
    if line.startswith("./") or line.startswith(".\\"):
        line = line[2:]
    return line.replace("\\", "/") if os.sep == "\\" else line


def _rel_prefix(target: Path, workspace: Path) -> str:
    """Prefix to prepend to rg paths (rg runs with cwd=target dir)."""
    d = display_path(target, workspace)
    return "" if d == "." else d.rstrip("/") + "/"


# ─── Glob ────────────────────────────────────────────────────────────────────

class GlobTool(Tool):
    name: ClassVar[str] = "Glob"
    description: ClassVar[str] = (
        "Find files by glob pattern, e.g. \"**/*.py\", \"src/**/*.{ts,tsx}\", \"*.md\" (no slash = top level of `path` "
        "only; use **/ to recurse). Respects .gitignore and skips .git/node_modules/venvs. Results are sorted by "
        "modification time, newest first, and capped at 100. Use this to locate files by name; use Grep to search contents."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern relative to `path`"},
            "path": {"type": "string", "description": "Directory to search in (default: workspace root)"},
            "head_limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Max paths to return (default 100)"},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = True
    default_permission: ClassVar[str] = "allow"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        pattern = str(args.get("pattern") or "").strip()
        if not pattern:
            raise ToolError("Glob requires 'pattern'.")
        if "\x00" in pattern or "\x00" in str(args.get("path") or ""):
            raise ToolError("Glob 'pattern' and 'path' must not contain a null byte; remove it.")
        limit = int_arg(args, "head_limit", 100, lo=1, hi=2000)
        root = resolve_path(ctx, args.get("path") or ".", allow_git_read=True)

        pattern = pattern.replace("\\", "/")
        # An absolute pattern (or one with ../) is re-rooted at its literal prefix.
        if os.path.isabs(pattern) or pattern.startswith("../") or pattern.startswith("~"):
            parts = pattern.split("/")
            lit: list[str] = []
            for part in parts:
                if any(ch in part for ch in "*?[{"):
                    break
                lit.append(part)
            base = "/".join(lit) or "/"
            root = resolve_path(ctx, base, allow_git_read=True)
            pattern = "/".join(parts[len(lit):]) or "*"
        elif pattern.startswith("./"):
            pattern = pattern[2:]

        if not root.exists():
            raise ToolError(f"Directory not found: {args.get('path') or '.'}{missing_hint(ctx, root)}")
        if not root.is_dir():
            raise ToolError(f"Glob 'path' must be a directory: {args.get('path')}")

        pattern = _nfc(pattern)
        regex = glob_to_regex(pattern, ignore_case=(os.name == "nt"))
        as_written = glob_to_regex(literal_brackets(pattern), ignore_case=(os.name == "nt")) if "[" in pattern else regex

        wanted_heavy = {seg for seg in pattern.split("/") if seg in HEAVY_DIRS}
        no_ignore = envvars.on("AXON_GLOB_NO_IGNORE")      # opt in: also list files .gitignore hides
        matches: list[tuple[float, str]] = []
        for rel in self._candidates(root, no_ignore, not envvars.off("AXON_GLOB_HIDDEN"), bool(wanted_heavy)):
            if not no_ignore and any(seg in HEAVY_DIRS and seg not in wanted_heavy for seg in rel.split("/")[:-1]):
                continue
            name = _nfc(rel)
            if regex.match(name) or as_written.match(name):
                fp = root / rel
                try:
                    mtime = fp.stat().st_mtime
                except OSError:
                    continue
                matches.append((mtime, display_path(fp, ctx.workspace)))

        if not matches:
            folder = f" '{pattern.rstrip('/')}' is a folder: use '{pattern.rstrip('/')}/**' for what is in it." if (root / pattern).is_dir() else ""
            return f"No files matched pattern '{pattern}' in {_where(root, ctx.workspace)}.{folder}"
        matches.sort(key=lambda x: (-x[0], x[1]))
        paths = [m[1] for m in matches]
        # Whole paths only, up to head_limit and the output cap, so the count of what is left out is exact.
        room, shown = output_cap(ctx, 30_000) - 200, 0
        for path in paths[:limit]:
            room -= len(path) + 1
            if room < 0 and shown:
                break
            shown += 1
        out = "\n".join(paths[:shown])
        if len(paths) > shown:
            how = "Narrow the pattern or raise head_limit" if shown == limit else "Narrow the pattern: this result is full"
            out += f"\n\n[... {len(paths) - shown} more files matched. {how} ...]"
        return out

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error or output.startswith("No files matched"):
            return default_summary(output, is_error) if is_error else "no files matched"
        m = re.search(r"\n\n\[\.\.\. (\d+) more files matched\. [^\n]* \.\.\.\]$", output)
        listing = output[:m.start()] if m else output      # a path may itself start with "[", as in "[id].tsx"
        shown = len([ln for ln in listing.split("\n") if ln])
        extra = int(m.group(1)) if m else 0
        return plural(shown + extra, "file") + (f" (showing {shown})" if extra else "")

    @staticmethod
    def _candidates(root: Path, no_ignore: bool = True, hidden: bool = True, heavy: bool = False) -> Iterable[str]:
        rg = find_rg()
        if rg:
            cmd = [rg, "--files", "--no-config", "--no-require-git", "-g", "!.git", "--no-messages"]
            cmd += ["--hidden"] if hidden else []
            cmd += ["--no-ignore"] if no_ignore else []
            from axon.permissions.paths import search_exclusions
            cmd += search_exclusions(root)
            try:
                res = subprocess.run(
                    cmd + ["."], cwd=str(root), capture_output=True, timeout=search_timeout(),
                    stdin=subprocess.DEVNULL, env=childenv.scrubbed(),
                )
                if res.returncode in (0, 1):
                    text = res.stdout.decode("utf-8", errors="replace")
                    return [_norm(ln) for ln in text.splitlines() if ln]
            except (OSError, subprocess.SubprocessError):
                pass
        out: list[str] = []
        for fp in iter_files(root, include_hidden=hidden, respect_gitignore=not no_ignore, skip_heavy=not (no_ignore or heavy)):
            try:
                out.append(fp.relative_to(root).as_posix())
            except ValueError:
                continue
            if len(out) >= 200_000:
                break
        return out


# ─── Grep ────────────────────────────────────────────────────────────────────

_LITERAL_NOTE = ("The pattern is not a valid regular expression ({}), so it was searched for as plain text. "
                 "To use it as an expression, escape ( ) {{ }} [ ] with a backslash.")


class GrepTool(Tool):
    name: ClassVar[str] = "Grep"
    description: ClassVar[str] = (
        "Search file contents with a regular expression (ripgrep syntax; literal braces/parens need escaping, "
        "e.g. \"interface\\{\\}\"). Respects .gitignore (pass a gitignored file's path to search it). output_mode: "
        "\"content\" (default; matching lines as "
        "path:line:text, with optional context -A/-B/-C), \"files_with_matches\" (paths only, cheapest), or "
        "\"count\" (matches per file, then a total). Filter with `glob` (e.g. \"*.py\", \"src/**/*.ts\") or `type` (py, js, ts, go, "
        "rust, java...). Use -i for case-insensitive, multiline=true for patterns spanning lines. Results are "
        "capped by head_limit (default 100 entries); page with offset. Always use this instead of grep/rg via Bash."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Regular expression to search for"},
            "path": {"type": "string", "description": "File or directory to search (default: workspace root)"},
            "glob": {"type": "string", "description": "Glob filter for files, e.g. \"*.js\" or \"**/*.{ts,tsx}\""},
            "type": {"type": "string", "description": "File type filter, e.g. py, js, ts, go, rust, java, md"},
            "output_mode": {"type": "string", "enum": ["content", "files_with_matches", "count"],
                            "description": "Output format (default \"content\")"},
            "-i": {"type": "boolean", "description": "Case-insensitive search"},
            "-n": {"type": "boolean", "description": "Show line numbers in content mode (default true)"},
            "-A": {"type": "integer", "minimum": 0, "maximum": 50, "description": "Lines of context after each match (content mode)"},
            "-B": {"type": "integer", "minimum": 0, "maximum": 50, "description": "Lines of context before each match (content mode)"},
            "-C": {"type": "integer", "minimum": 0, "maximum": 50, "description": "Lines of context before and after each match (content mode)"},
            "multiline": {"type": "boolean", "description": "Let . match newlines and patterns span lines (default false)"},
            "head_limit": {"type": "integer", "minimum": 1, "maximum": 5000, "description": "Max output entries (lines/files/counts); default 100"},
            "offset": {"type": "integer", "minimum": 0, "description": "Skip this many entries before head_limit applies"},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = True
    default_permission: ClassVar[str] = "allow"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        pattern = args.get("pattern")
        if not pattern:
            raise ToolError("Grep requires 'pattern'.")
        pattern = str(pattern)
        mode = str(args.get("output_mode") or "content")
        if mode not in ("content", "files_with_matches", "count"):
            raise ToolError("output_mode must be one of: content, files_with_matches, count.")
        opts = {
            "i": bool_arg(args, "-i", False) or bool_arg(args, "case_insensitive", False),
            "n": bool_arg(args, "-n", True),
            "A": int_arg(args, "-A", 0, lo=0, hi=50),
            "B": int_arg(args, "-B", 0, lo=0, hi=50),
            "C": int_arg(args, "-C", 0, lo=0, hi=50),
            "multiline": bool_arg(args, "multiline", False),
            "glob": str(args.get("glob") or "").strip(),
            "type": str(args.get("type") or "").strip().lower(),
        }
        if opts["C"]:
            opts["A"] = opts["A"] or opts["C"]
            opts["B"] = opts["B"] or opts["C"]
        if opts["type"] and opts["type"] not in TYPE_EXTENSIONS and not find_rg():
            raise ToolError(f"Unknown file type '{opts['type']}'. Known: {', '.join(sorted(TYPE_EXTENSIONS))}.")
        limit = int_arg(args, "head_limit", 100, lo=1, hi=5000)
        offset = int_arg(args, "offset", 0, lo=0)
        fetch = 10**9 if mode == "count" else limit + offset   # the count total covers every match

        target = resolve_path(ctx, args.get("path") or ".", allow_git_read=True)
        if not target.exists():
            raise ToolError(f"Path not found: {args.get('path')}{missing_hint(ctx, target)}")
        if "\n" in pattern or "\\n" in pattern:
            opts["multiline"] = True        # a pattern with a line break can only match this way
            pattern = re.sub(r"(?<!\\)((?:\\\\)*)(?:\n|\\n)(?![^\[]*\])", r"\1\\r?\\n", pattern)     # and in a CRLF file too
        permissions = getattr(getattr(ctx, "agent", None), "permissions", None)
        # a file named by itself was already judged (and perhaps approved) by the permission check
        hides = permissions.read_filter() if hasattr(permissions, "read_filter") and target.is_dir() else None
        opts["hides"], opts["hidden"] = hides, set()

        entries: list[str] | None = None
        rg = find_rg()
        if rg:
            entries = self._rg(rg, pattern, target, ctx, mode, opts, fetch)
        if entries is None:
            entries = self._python(pattern, target, ctx, mode, opts, fetch)
        notes = f"\n[{opts['note']}]" if opts.get("note") else ""
        if opts["hidden"]:
            notes += f"\n[{plural(len(opts['hidden']), 'file')} with matches left out: a permission rule covers reading {'it' if len(opts['hidden']) == 1 else 'them'}.]"

        if not entries:
            return f"No matches found for pattern '{pattern}'.{notes}"
        if offset >= len(entries) and offset:
            return f"No entries at this offset (offset={offset}; the pattern has {len(entries)}{'+' if len(entries) >= fetch else ''} entries). Reset or widen the offset."
        page = entries[offset:offset + limit]
        truncated = len(entries) > offset + limit
        body = "\n".join(page)
        if mode == "files_with_matches":
            body = f"Found {len(page)}{'+' if truncated else ''} file(s)\n" + body
        if truncated:
            body += f"\n\n[... results truncated at head_limit={limit}. Narrow the pattern/path/glob ...]"
        if mode == "count":
            nums = [ln.rsplit(":", 1)[1] for ln in entries if ":" in ln]
            total = sum(int(n) for n in nums if n.isdigit())
            body += f"\n\nTotal: {plural(total, 'match', 'matches')} across {plural(len(nums), 'file')}"
        return cap_text(body, output_cap(ctx, 30_000), "Narrow the search or use files_with_matches") + notes

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return default_summary(output, True)
        if output.startswith("No matches"):
            return "no matches"
        mode = str(args.get("output_mode") or "content")
        lines = [ln for ln in output.split("\n") if ln and not ln.startswith(("[", "Found ", "Total: ")) and ln != "--"]
        more = "+" if "truncated at head_limit" in output else ""
        if mode == "files_with_matches":
            return plural(len(lines), "file") + more
        if mode == "count":
            # The Total line covers every file; the listed page may be cut at head_limit.
            tm = re.search(r"^Total: ([\d,]+) matches? across ([\d,]+) files?$", output, re.M)
            if tm:
                n_matches = int(tm.group(1).replace(",", ""))
                n_files = int(tm.group(2).replace(",", ""))
                return f"{plural(n_matches, 'match', 'matches')} in {plural(n_files, 'file')}"
            total = 0
            for ln in lines:
                try:
                    total += int(ln.rsplit(":", 1)[1])
                except (IndexError, ValueError):
                    pass
            return f"{plural(total, 'match', 'matches')} in {plural(len(lines), 'file')}{more}"
        files: set[str] = set()
        hits = 0
        rx = re.compile(r"^(.*?):(\d+):") if bool_arg(args, "-n", True) else re.compile(r"^(.*?):")
        for ln in lines:
            m = rx.match(ln)
            if m:
                hits += 1
                files.add(m.group(1))
        return f"{plural(hits, 'match', 'matches')}{more} in {plural(len(files), 'file')}"

    # ── ripgrep backend ──
    def _rg(self, rg: str, pattern: str, target: Path, ctx: ToolContext, mode: str,
            opts: dict[str, Any], limit: int) -> list[str] | None:
        cmd = [rg, "--no-config", "--no-require-git", "--crlf", "--null", "--color=never", "--hidden", "-g", "!.git", "--no-messages", "--max-columns=500",
               "--max-columns-preview"]
        if not any(part in HEAVY_DIRS for part in target.parts):
            for heavy in sorted(HEAVY_DIRS - {".git"}):
                cmd += ["-g", f"!{heavy}/"]
        if opts["i"]:
            cmd.append("-i")
        if opts["multiline"]:
            cmd += ["-U", "--multiline-dotall"]
        for g in _split_globs(opts["glob"]):
            cmd += ["-g", g]
        if opts["type"]:
            for ext in TYPE_EXTENSIONS.get(opts["type"], ()):      # also the names rg does not know, such as tsx
                cmd += ["--type-add", f"{opts['type']}:*{ext}"] if opts["type"] != "c++" else []
            cmd += ["-t", "cpp" if opts["type"] == "c++" else opts["type"]]
        if target.is_dir():
            from axon.permissions.paths import search_exclusions
            cmd += search_exclusions(target)       # after the caller's glob: the last matching glob wins
        cmd.append("--with-filename")
        if mode == "files_with_matches":
            cmd.append("-l")
        elif mode == "count":
            cmd.append("-c")
        else:
            cmd.append("--no-heading")
            if opts["n"]:
                cmd.append("-n")
            if opts["A"]:
                cmd += ["-A", str(opts["A"])]
            if opts["B"]:
                cmd += ["-B", str(opts["B"])]
        cmd += opts.get("engine", [])
        cmd += ["-e", pattern, "--"]
        if target.is_file():
            cwd = target.parent
            cmd.append(target.name)
            prefix = _rel_prefix(target.parent, ctx.workspace)
        else:
            cwd = target
            cmd.append(".")
            prefix = _rel_prefix(target, ctx.workspace)
        try:
            proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, env=childenv.scrubbed())
        except OSError:
            return None
        import threading
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        out_lines: list[str] = []
        verdicts: dict[str, bool] = {}
        budget = limit + 1

        def shown(line: str) -> str | None:
            """An output line with its path as Axon writes it; None when a rule covers reading that file."""
            name, end, rest = line.partition("\0")
            if not end:
                return line                   # "--" between groups
            path = prefix + _norm(name)
            if opts["hides"] is not None:
                if path not in verdicts:
                    verdicts[path] = opts["hides"](path)
                    if verdicts[path]:
                        opts["hidden"].add(path)
                if verdicts[path]:
                    return None
            if mode == "files_with_matches":
                return path
            sep = "-" if mode == "content" and re.match(r"\d+-", rest) and opts["n"] else ":"
            return f"{path}{sep}{rest}"
        timer = threading.Timer(search_timeout(), _kill)
        timer.daemon = True
        timer.start()
        capped = False
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                for piece in text.split("\0")[:-1] if mode == "files_with_matches" else [text]:
                    line = shown(piece + "\0" if mode == "files_with_matches" else piece)
                    if line is not None and not (line == "--" and out_lines[-1:] in ([], ["--"])):
                        out_lines.append(line)
                if len(out_lines) >= budget:
                    capped = True
                    proc.kill()  # global cap reached; stop early
                    break
            # Drain stderr in a bounded way (rg writes little there with --no-messages).
            stderr = proc.stderr.read(65536).decode("utf-8", errors="replace") if proc.stderr else ""
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                code = -1
        finally:
            timer.cancel()
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass

        if timed_out.is_set() and not capped:
            if not out_lines:
                raise ToolError(f"Grep timed out after {search_timeout()}s. Narrow 'path', 'glob' or 'type'.")
            out_lines.append(f"[search timed out after {search_timeout()}s; results are partial]")
        elif not out_lines and code == 2:
            again = self._second_try(stderr, opts)
            if again:
                return self._rg(rg, pattern, target, ctx, mode, opts, limit)
            raise ToolError(f"Grep failed for pattern '{pattern}': {stderr.strip() or 'invalid regex or path'}")
        if out_lines[-1:] == ["--"]:
            out_lines.pop()
        if mode == "files_with_matches":
            return _sort_by_mtime(out_lines, ctx.workspace)
        return out_lines

    @staticmethod
    def _second_try(stderr: str, opts: dict[str, Any]) -> bool:
        """A pattern ripgrep's own engine refuses: look-around goes to PCRE2, and text that is no regular expression
        (``foo(``, ``interface X{}``) is searched for as it stands. False when nothing is left to try."""
        tried = opts.get("engine")
        if tried is None and ("look-around" in stderr or "backreferences" in stderr):
            opts["engine"] = ["-P"]
            return True
        if tried is None and "regex parse error" in stderr:
            why = next((ln.split(":", 1)[1].strip() for ln in stderr.splitlines() if ln.startswith("error:")), "it does not parse")
            opts["engine"] = ["-F"]
            opts["note"] = _LITERAL_NOTE.format(why)
            return True
        return False

    # ── pure-Python backend ──
    def _python(self, pattern: str, target: Path, ctx: ToolContext, mode: str,
                opts: dict[str, Any], limit: int) -> list[str]:
        flags = re.IGNORECASE if opts["i"] else 0
        if opts["multiline"]:
            flags |= re.DOTALL | re.MULTILINE
        pattern = re.sub(r"\[:(\w+):\]", lambda m: _POSIX_CLASSES.get(m.group(1), m.group(0)), pattern)
        try:
            with warnings.catch_warnings():        # "possible nested set" would be printed over the chat
                warnings.simplefilter("ignore")
                regex = re.compile(pattern, flags)
        except re.error as e:
            regex = re.compile(re.escape(pattern), flags)
            opts["note"] = _LITERAL_NOTE.format(e)

        globs = [(glob_to_regex(g.removeprefix("!")), "/" in g, g.startswith("!")) for g in _split_globs(opts["glob"])]
        deadline = time.monotonic() + search_timeout()
        partial = f"[search timed out after {search_timeout()}s; results are partial]"
        exts = TYPE_EXTENSIONS.get(opts["type"]) if opts["type"] else None

        base = target if target.is_dir() else target.parent
        results: list[str] = []
        files_hit: list[str] = []
        for fp in iter_files(target, include_hidden=True, skip_heavy=not any(part in HEAVY_DIRS for part in target.parts)):
            if time.monotonic() > deadline:
                results.append(partial)
                files_hit.append(partial)
                break
            if fp.is_symlink():
                continue    # like ripgrep: a link found in a folder is not followed (it may point at ~/.ssh/id_rsa)
            if exts and fp.suffix.lower() not in exts:
                continue
            if globs and target.is_dir():
                rel_to_base = fp.relative_to(base).as_posix()
                hits_ = [neg for rx, has_slash, neg in globs if rx.match(_nfc(rel_to_base if has_slash else fp.name))]
                if any(hits_) or (not hits_ and not all(neg for _, _, neg in globs)):
                    continue
            try:
                st = fp.stat()
                # FIFOs/sockets/devices would block or never end; only search regular files.
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_GREP_FILE_BYTES:
                    continue
                data = fp.read_bytes()
            except OSError:
                continue
            if is_binary_bytes(data):
                continue
            text, _ = decode_bytes(data)
            rel = display_path(fp, ctx.workspace)
            if opts["hides"] is not None and regex.search(text) and opts["hides"](rel):
                opts["hidden"].add(rel)
                continue

            if opts["multiline"]:
                found = list(regex.finditer(text))
                if not found:
                    continue
                if mode == "files_with_matches":
                    files_hit.append(rel)
                elif mode == "count":
                    results.append(f"{rel}:{len(found)}")
                else:
                    for m in found:
                        ln = text.count("\n", 0, m.start()) + 1
                        snippet = m.group(0).replace("\r", "")
                        for k, part in enumerate(snippet.split("\n")):
                            results.append(f"{rel}:{ln + k}:{part[:500]}" if opts["n"] else f"{rel}:{part[:500]}")
                        if len(results) > limit:
                            return results
                continue

            lines = text.split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            lines = [l[:-1] if l.endswith("\r") else l for l in lines]
            hits = [i for i, l in enumerate(lines) if regex.search(l)]
            if not hits:
                continue
            if mode == "files_with_matches":
                files_hit.append(rel)
                if len(files_hit) > limit * 5:
                    break
                continue
            if mode == "count":
                results.append(f"{rel}:{len(hits)}")
                if len(results) > limit:
                    return results
                continue
            a, b = opts["A"], opts["B"]
            hit_set = set(hits)
            last_printed = -2
            for i in hits:
                lo, hi = max(0, i - b), min(len(lines) - 1, i + a)
                if last_printed >= 0 and lo > last_printed + 1 and (a or b):
                    results.append("--")
                for j in range(max(lo, last_printed + 1), hi + 1):
                    sep = ":" if j in hit_set else "-"
                    txt = lines[j][:500]
                    results.append(f"{rel}{sep}{j + 1}{sep}{txt}" if opts["n"] else f"{rel}{sep}{txt}")
                    last_printed = j
                if len(results) > limit:
                    return results
        if mode == "files_with_matches":
            return _sort_by_mtime(files_hit, ctx.workspace)
        return results


def _sort_by_mtime(paths: list[str], workspace: Path) -> list[str]:
    def key(rel: str) -> float:
        p = Path(rel)
        p = p if p.is_absolute() else workspace / rel
        try:
            return -p.stat().st_mtime
        except OSError:
            return 0.0
    return sorted(paths, key=key)


# ─── Ls ──────────────────────────────────────────────────────────────────────

def _fmt_size(sz: int) -> str:
    if sz >= 1_048_576:
        return f"{sz / 1_048_576:.1f} MB"
    if sz >= 1024:
        return f"{sz / 1024:.1f} KB"
    return f"{sz} B"


class LsTool(Tool):
    name: ClassVar[str] = "Ls"
    description: ClassVar[str] = (
        "List a directory. depth=1 (default) shows immediate children (directories end with '/'); depth>1 renders "
        "a tree (max 6) that skips .git, node_modules, virtualenvs and caches. Use `ignore` for extra glob "
        "patterns to hide, detailed=true for file sizes. Prefer Glob/Grep when you know what you are looking for."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Directory to list (default: workspace root)"},
            "depth": {"type": "integer", "minimum": 1, "maximum": 6, "description": "Levels to descend (default 1)"},
            "ignore": {"type": "array", "items": {"type": "string"}, "description": "Glob patterns of names to hide"},
            "detailed": {"type": "boolean", "description": "Show file sizes and totals (default false)"},
        },
        "required": [],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = True
    default_permission: ClassVar[str] = "allow"
    MAX_ENTRIES: ClassVar[int] = 600

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        raw = args.get("path") or "."
        p = resolve_path(ctx, raw, allow_git_read=True)
        if not p.exists():
            raise ToolError(f"Directory not found: {raw}{missing_hint(ctx, p)}")
        if not p.is_dir():
            raise ToolError(f"Path is a file, not a directory: {raw}. Use Read to view it.")
        depth = int_arg(args, "depth", int_arg(args, "max_depth", 1, lo=1, hi=6), lo=1, hi=6)
        detailed = bool_arg(args, "detailed", False)
        include_hidden = bool_arg(args, "include_hidden", True)
        ignore = args.get("ignore") or []
        if isinstance(ignore, str):
            ignore = [ignore]
        ignore = [str(x) for x in ignore]

        stats = {"dirs": 0, "files": 0, "truncated": False}
        lines: list[str] = []

        def visible(e: Path) -> bool:
            if e.name in JUNK_FILES or e.name == ".git":
                return False
            if not include_hidden and e.name.startswith("."):
                return False
            return not any(fnmatch(e.name, pat) for pat in ignore)

        def entries_of(d: Path) -> list[Path]:
            try:
                items = [e for e in d.iterdir() if visible(e)]
            except OSError:
                return []
            return sorted(items, key=lambda x: (not _is_dir(x), x.name.lower()))

        def label(e: Path) -> str:
            if _is_dir(e):
                return e.name + "/"
            if detailed:
                try:
                    return f"{e.name} ({_fmt_size(e.stat().st_size)})"
                except OSError:
                    return e.name
            return e.name

        if depth == 1:
            for e in entries_of(p):
                if len(lines) >= self.MAX_ENTRIES:
                    stats["truncated"] = True
                    break
                stats["dirs" if _is_dir(e) else "files"] += 1
                lines.append(label(e))
            if not lines:
                return "(Empty directory)"
        else:
            lines.append(f"{display_path(p, ctx.workspace).rstrip('/') or '.'}/")

            def walk(d: Path, prefix: str, level: int) -> None:
                items = entries_of(d)
                for idx, e in enumerate(items):
                    if len(lines) >= self.MAX_ENTRIES:
                        stats["truncated"] = True
                        return
                    last = idx == len(items) - 1
                    conn = "└── " if last else "├── "
                    is_dir = _is_dir(e)
                    stats["dirs" if is_dir else "files"] += 1
                    if is_dir and e.name in HEAVY_DIRS:
                        lines.append(f"{prefix}{conn}{e.name}/ (skipped)")
                        continue
                    lines.append(f"{prefix}{conn}{label(e)}")
                    if is_dir and level < depth and not e.is_symlink():
                        walk(e, prefix + ("    " if last else "│   "), level + 1)

            walk(p, "", 1)

        out = "\n".join(lines)
        if stats["truncated"]:
            out += f"\n... [truncated after {self.MAX_ENTRIES} entries; list a subdirectory or use Glob]"
        if detailed or depth > 1:
            out += f"\n\n({stats['dirs']} directories, {stats['files']} files)"
        return cap_text(out, output_cap(ctx, 30_000))

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return default_summary(output, True)
        if output.startswith("(Empty"):
            return "empty directory"
        m = re.search(r"\((\d+) directories, (\d+) files\)", output)
        if m:
            return f"{plural(int(m.group(1)), 'directory', 'directories')}, {plural(int(m.group(2)), 'file')}"
        entries = [ln for ln in output.split("\n") if ln and not ln.startswith("...")]
        dirs = sum(1 for e in entries if e.endswith("/"))
        return f"{plural(dirs, 'directory', 'directories')}, {plural(len(entries) - dirs, 'file')}"


def _is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False
