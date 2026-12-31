#!/usr/bin/env python3
"""Fail if a built wheel or sdist holds a stray file or something that looks like a real key or token.

    python scripts/check_release.py dist/*            # what CI and scripts/release.py run

A member must match the allow-list below (folder and extension) and, inside a git checkout, be a tracked file (the release notes are the one exception): an
untracked note in src/axon/ has an allowed extension but must still never ship. Every member is scanned for key
shapes, and by gitleaks as well when it is installed. A finding prints the archive, file, line and kind, never the
value. Values that only look like keys are listed by SHA-256 in ``KNOWN_FAKES``. Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent


class Finding(NamedTuple):
    archive: str
    path: str
    line: int  # 0 when the finding is about the file itself
    kind: str
    digest: str = ""  # SHA-256 of the matched value, for KNOWN_FAKES

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{self.archive}: {where}: {self.kind}" + (f" (sha256 {self.digest})" if self.digest else "")


# ---------------------------------------------------------------------------
# Allow-list
# ---------------------------------------------------------------------------

_NAME = r"[^/.][^/]*"  # one path part that is not hidden
_DIRS = rf"(?:{_NAME}/)*"

# Paths inside the installed package, relative to axon/.
_PACKAGE = [
    rf"{_DIRS}{_NAME}\.py",
    r"CHANGELOG\.md",
    r"py\.typed",
    rf"browser_extension/{_NAME}\.(?:js|css|html|json|md)",
    rf"browser_extension/sw/{_NAME}\.js",
    rf"browser_extension/icons/{_NAME}\.(?:png|svg)",
    rf"evals/{_NAME}\.jsonl",
    rf"features/agents/{_NAME}\.md",
    rf"features/i18n/{_NAME}\.json",
    r"features/icons/icon-\d+\.png",
    rf"features/web/js/{_NAME}\.js",
    rf"features/web/css/{_NAME}\.css",
    rf"features/templates/{_NAME}/template\.json",
    rf"features/templates/{_NAME}/{_DIRS}{_NAME}\.tmpl",
    rf"marketplace/data/{_NAME}\.json",
]
_WHEEL = [rf"axon/(?:{p})" for p in _PACKAGE] + [
    r"axon_terminal-[^/]+\.dist-info/(?:METADATA|RECORD|WHEEL|entry_points\.txt|top_level\.txt)",
]
# Relative to the sdist's single top folder. MANIFEST.in keeps the tests out.
_SDIST = [rf"src/axon/(?:{p})" for p in _PACKAGE] + [
    r"PKG-INFO",
    r"README\.md",
    r"pyproject\.toml",
    r"setup\.cfg",
    r"src/axon_terminal\.egg-info/(?:PKG-INFO|(?:SOURCES|dependency_links|entry_points|requires|top_level)\.txt)",
    r"MANIFEST\.in",
]
# Written by the build itself, so git does not track them.
_GENERATED = re.compile(r"PKG-INFO|setup\.cfg|src/axon_terminal\.egg-info/.*|axon_terminal-[^/]+\.dist-info/.*")


def allowed(kind: str, name: str) -> bool:
    return any(re.fullmatch(p, name) for p in (_WHEEL if kind == "wheel" else _SDIST))


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

_PATTERNS = [
    ("Anthropic API key", r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("OpenAI API key", r"sk-(?:proj-|svcacct-|admin-)[A-Za-z0-9_\-]{20,}|sk-[A-Za-z0-9]{32,}"),
    ("OpenRouter API key", r"sk-or-v1-[A-Za-z0-9]{32,}"),
    ("GitHub token", r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,}"),
    ("PyPI token", r"pypi-AgE[A-Za-z0-9_\-]{40,}"),
    ("npm token", r"npm_[A-Za-z0-9]{36,}"),
    ("AWS access key", r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"),
    ("Google API key", r"AIza[0-9A-Za-z_\-]{35}"),
    ("Slack token", r"xox[abeoprs]-[A-Za-z0-9\-]{20,}"),
    ("Groq API key", r"gsk_[A-Za-z0-9]{40,}"),
    ("Hugging Face token", r"hf_[A-Za-z0-9]{30,}"),
    ("xAI API key", r"xai-[A-Za-z0-9]{40,}"),
    ("NVIDIA API key", r"nvapi-[A-Za-z0-9_\-]{40,}"),
    ("Stripe live key", r"(?:sk|rk)_live_[A-Za-z0-9]{20,}"),
    ("JSON web token", r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    ("private key", r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY(?: BLOCK)?-----(?:\\[rn]|\s)*[A-Za-z0-9+/=]{40,}"),
]
_SECRETS = [(kind, re.compile(rf"(?<![A-Za-z0-9])(?:{p})")) for kind, p in _PATTERNS]

# SHA-256 of values in the package that look like keys and are not: the extension's public key.
# Add a value only after checking that it is not a secret.
KNOWN_FAKES: frozenset[str] = frozenset({
    "02200165a43d928297ca2b0245b2b0af6dd80054d600c93fced24feaf4cc1337",  # axon/browser_extension/manifest.json
})


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def scan_text(archive: str, path: str, data: bytes) -> list[Finding]:
    text = data.decode("latin-1")  # every byte maps to one character, so binary files are scanned too
    found = []
    for kind, pattern in _SECRETS:
        for m in pattern.finditer(text):
            digest = _digest(m.group())
            if digest not in KNOWN_FAKES:
                found.append(Finding(archive, path, text.count("\n", 0, m.start()) + 1, kind, digest))
    return found


def gitleaks_scan(exe: str, archive: str, folder: Path) -> list[Finding]:
    """Run gitleaks over the extracted files. Its report holds the values, so it is read from a pipe, never saved."""
    done = subprocess.run(
        [exe, "dir", ".", "--no-banner", "--log-level", "error", "--exit-code", "0", "--ignore-gitleaks-allow",
         "--report-format", "json", "--report-path", "-"],
        cwd=str(folder), capture_output=True, text=True, errors="replace",
    )
    if done.returncode != 0:
        return [Finding(archive, ".", 0, f"gitleaks failed to run (exit {done.returncode})")]
    found = []
    for hit in json.loads(done.stdout or "[]"):
        digest = _digest(hit.get("Secret", ""))
        if digest not in KNOWN_FAKES:
            found.append(Finding(archive, Path(hit["File"]).as_posix(), int(hit.get("StartLine", 0)),
                                 f"gitleaks {hit.get('RuleID', 'secret')}", digest))
    return found


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------

def members(archive: Path) -> list[tuple[str, bytes | None]]:
    """(name, content) of every entry that is not a folder; content is None for links and other special entries."""
    if archive.name.endswith(".whl"):
        with zipfile.ZipFile(archive) as z:
            return [(i.filename, z.read(i)) for i in z.infolist() if not i.is_dir()]
    out: list[tuple[str, bytes | None]] = []
    with tarfile.open(archive) as t:
        for m in t.getmembers():
            if m.isdir():
                continue
            handle = t.extractfile(m) if m.isfile() else None
            out.append((m.name, handle.read() if handle else None))
    return out


_UNTRACKED = "src/axon/CHANGELOG.md"       # the release notes: shipped, but kept out of the repository


def check_archive(archive: Path, tracked: set[str] | None = None, gitleaks: str | None = None) -> list[Finding]:
    label = archive.name
    if label.endswith(".whl"):
        kind = "wheel"
    elif label.endswith(".tar.gz"):
        kind = "sdist"
    else:
        return [Finding(label, label, 0, "not a wheel or an sdist")]
    try:
        entries = members(archive)
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        return [Finding(label, label, 0, f"cannot be opened ({type(exc).__name__})")]
    if not entries:
        return [Finding(label, label, 0, "the archive is empty")]

    top = label[: -len(".tar.gz")] + "/"
    found: list[Finding] = []
    with tempfile.TemporaryDirectory(prefix="axon-check-") as tmp:
        for i, (full, data) in enumerate(entries):
            name = full
            if kind == "sdist":
                name = full[len(top):] if full.startswith(top) else "../" + full  # never allowed
            if data is None:
                found.append(Finding(label, name, 0, "link or special file"))
                continue
            found += scan_text(label, name, data)
            if not allowed(kind, name):
                found.append(Finding(label, name, 0, "file is not on the allow-list"))
            elif tracked is not None and not _GENERATED.fullmatch(name):
                source = f"src/{name}" if kind == "wheel" else name
                if source not in tracked and source != _UNTRACKED:
                    found.append(Finding(label, name, 0, "file is not tracked by git"))
            if gitleaks:
                # Numbered folders: a member name is never used as a path outside tmp.
                folder = Path(tmp) / str(i)
                folder.mkdir()
                safe = Path(full).name or "member"
                (folder / safe).write_bytes(data)
        if gitleaks:
            names = [f if kind == "wheel" else f[len(top):] for f, _ in entries]
            for hit in gitleaks_scan(gitleaks, label, Path(tmp)):
                number = hit.path.split("/", 1)[0]
                found.append(hit._replace(path=names[int(number)]) if number.isdigit() else hit)
    return found


def tracked_files(root: Path = ROOT) -> set[str] | None:
    """The files git tracks in ``root``, or None when that cannot be asked."""
    try:
        done = subprocess.run(["git", "ls-files", "-z"], cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8")
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return {p for p in done.stdout.split("\0") if p} or None


def check(files: list[Path], tracked: set[str] | None, gitleaks: str | None) -> list[Finding]:
    found: list[Finding] = []
    for f in files:
        found += check_archive(f, tracked, gitleaks)
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="+", type=Path, help="the built wheel and sdist")
    args = ap.parse_args(argv)

    suffixes = {".whl" if f.name.endswith(".whl") else ".tar.gz" for f in args.files}
    if suffixes != {".whl", ".tar.gz"}:
        print("error: give both the wheel and the sdist", file=sys.stderr)
        return 2
    tracked = tracked_files()
    if tracked is None:
        print("error: run this from a git checkout, to tell stray files from the project's own", file=sys.stderr)
        return 2
    gitleaks = shutil.which("gitleaks")
    found = check(args.files, tracked, gitleaks)
    for finding in found:
        print(finding, file=sys.stderr)
    if found:
        print(f"error: {len(found)} problem(s) in the release files", file=sys.stderr)
        return 1
    print(f"release files ok: {', '.join(f.name for f in args.files)}"
          + (" (checked with gitleaks too)" if gitleaks else " (gitleaks is not installed)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
