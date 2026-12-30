"""
Workspace path resolution, workspace jail checks and sensitive-path guards.

Design:
- ``resolve_in_workspace`` resolves a user/model supplied path (relative paths are
  anchored at the workspace), follows symlinks, and *always* refuses credential stores
  (``~/.ssh``, ``~/.aws`` ...) and OS system directories.  With ``allow_outside=False``
  it additionally refuses anything that resolves outside the workspace (except the
  small read allowlist returned by :func:`outside_allowlist`).
- ``is_within`` / ``is_in_workspace`` compare real paths part by part, never with
  ``str.startswith`` - so ``/work2`` is not "inside" ``/work`` and ``C:\\Work`` equals
  ``c:/work``.  Different drives or UNC shares are simply "outside".
- Names that differ only in letter case or Unicode form are the same place when the file
  system says so (:func:`same_place`): ``~/.SSH`` is ``~/.ssh`` on a usual macOS disk and
  another folder on a usual Linux one.
"""
from __future__ import annotations

import os
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Callable, Collection

from axon import storage
from axon.storage import axon_home as _axon_home
from axon.errors import PermissionDenied

IS_WINDOWS = sys.platform == "win32"

# Directory / file names that hold credentials.
# "shadow"/"gshadow" are the POSIX password hashes; the Windows SAM/SYSTEM hives live under
# %SystemRoot% which is blocked as a system directory (so no false positives for folders
# that merely happen to be called "system").
_CREDENTIAL_PARTS = {".ssh", ".aws", ".gnupg", ".netrc", ".vault", ".git-credentials", ".pgpass", ".azure", ".kube", "shadow", "gshadow"}

# Credential folders that sit one level below a shared folder: ~/.config/gh holds the GitHub token.
_CREDENTIAL_PAIRS = {(".config", "gh"), (".config", "gcloud"), (".config", "op"), (".docker", "config.json")}

_DOT_CREDENTIAL_PARTS = frozenset(n for n in _CREDENTIAL_PARTS if n.startswith("."))
_PAIR_FOLDERS = frozenset(a for a, _ in _CREDENTIAL_PAIRS)

_POSIX_SYSTEM_DIRS = [
    "/etc",
    "/private/etc",
    "/System",
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/boot",
    "/private/var/root",
    "/private/var/db",
    "/.vol",            # macOS: opens any file by its number, whatever its path
]


def _windows_system_dirs() -> list[str]:
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    dirs = [root]
    for var, default in (("ProgramFiles", r"C:\Program Files"), ("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        dirs.append(os.environ.get(var) or default)
    return dirs


def system_dirs() -> list[str]:
    """OS directories that tools must never read or write."""
    return _windows_system_dirs() if IS_WINDOWS else list(_POSIX_SYSTEM_DIRS)


def _norm(p: str | Path) -> str:
    """Normalise for comparison: absolute, collapsed, case-folded on Windows."""
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _real(p: str | Path) -> Path:
    try:
        return Path(p).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(os.path.expanduser(str(p))))


# ─── Same name, same place? ─────────────────────────────────────────────────

_IGNORED_IN_NAMES = dict.fromkeys([0x200C, 0x200D, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF])
_PC_CASE_SENSITIVE = 11        # macOS pathconf(2); Python has no name for it


def fold(name: str) -> str:
    """A file name with the differences removed that some file system ignores: letter case, Unicode form and (HFS+)
    invisible characters. Equal folds only mean "maybe the same file": :func:`same_place` asks the file system."""
    if IS_WINDOWS and len(name) > 3:       # "x::$DATA", "x." and "x " open x
        name = name.split(":")[0].rstrip(". ")
    if name.isascii():
        return name.lower()
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", name).casefold()).translate(_IGNORED_IN_NAMES)


def folds_case(folder: str | Path) -> bool:
    """True when names in ``folder`` (or its nearest existing parent) are found whatever their letter case."""
    if IS_WINDOWS:
        return True
    d = Path(folder)
    while not d.is_dir() and d.parent != d:
        d = d.parent
    if sys.platform == "darwin":
        try:
            return os.pathconf(d, _PC_CASE_SENSITIVE) == 0
        except (OSError, ValueError):
            pass                            # a network or foreign volume that does not say: try it out below
    try:
        dev = d.stat().st_dev
        while d.parent != d and d.stat().st_dev == dev:
            with os.scandir(d) as entries:
                names = [e.name for _, e in zip(range(50), entries)]
            for name in names:
                if name.swapcase() != name and name.isascii():
                    try:
                        return os.path.samestat(os.lstat(d / name), os.lstat(d / name.swapcase()))
                    except FileNotFoundError:
                        return False
            d = d.parent                    # nothing to try here; the folder above is on the same disk
    except OSError:
        pass                                # unreadable: use what is usual on this system
    return sys.platform == "darwin"


def same_place(a: Path, b: Path) -> bool:
    """True when two resolved paths of the same length, spelled differently, lead to the same file, or would once it exists."""
    if a == b:
        return True
    if len(a.parts) != len(b.parts) or any(x != y and fold(x) != fold(y) for x, y in zip(a.parts, b.parts)):
        return False
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        pass
    if os.path.lexists(a) != os.path.lexists(b):
        return False                        # one spelling finds a file and the other does not
    if a.parent == a or not same_place(a.parent, b.parent):
        return False
    same_form = sys.platform == "darwin" and unicodedata.normalize("NFC", a.name) == unicodedata.normalize("NFC", b.name)
    return a.name == b.name or same_form or folds_case(a.parent)


def _below(root: Path, path: Path) -> tuple[str, ...] | None:
    """The parts of ``path`` below ``root`` (both resolved), or None when it is not ``root`` or inside it."""
    n = len(root.parts)
    if len(path.parts) < n:
        return None
    return path.parts[n:] if path.parts[:n] == root.parts or same_place(root, Path(*path.parts[:n])) else None


def named(path: Path, i: int, names: Collection[str]) -> str | None:
    """The one of ``names`` (lower case) that part ``i`` of ``path`` is, by the rules of the disk it is on."""
    part = path.parts[i]
    if part in names:
        return part
    folded = fold(part)
    if i == 0 or folded not in names:
        return None
    parent = Path(*path.parts[:i])
    return folded if same_place(parent / part, parent / folded) else None


def is_within(root: str | Path, path: str | Path) -> bool:
    """True when ``path`` is ``root`` or lies below it (symlinks resolved)."""
    return _below(_real(root), _real(path)) is not None


def _is_credential_path(resolved: Path) -> str | None:
    for i, part in enumerate(resolved.parts):
        # "shadow" is a password file only in that spelling: folders called Shadow are ordinary source code
        hit = named(resolved, i, _DOT_CREDENTIAL_PARTS) or (part if part in _CREDENTIAL_PARTS else None)
        if hit:
            return hit
        first = named(resolved, i, _PAIR_FOLDERS)
        if first and i + 1 < len(resolved.parts):
            second = named(resolved, i + 1, {b for a, b in _CREDENTIAL_PAIRS if a == first})
            if second:
                return f"{first}/{second}"
    if named(resolved, len(resolved.parts) - 1, {".env"}) and is_within(_axon_home(), resolved):
        return ".axon/.env"
    return axon_secret(resolved)


def _axon_homes() -> list[Path]:
    """The Axon home in use and the default one: with ``AXON_HOME`` set, ``~/.axon`` still holds its own keys."""
    homes = [_real(_axon_home())]
    try:
        default = _real(Path.home() / ".axon")
    except RuntimeError:
        return homes
    return homes if default == homes[0] else [*homes, default]


def _file_id(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISREG(st.st_mode) and st.st_ino else None


def axon_secret(resolved: Path) -> str | None:
    """".axon/<name>" when ``resolved`` is a file Axon keeps keys, tokens or sign-ins in (``storage.SECRET_HOME_FILES``),
    by name, by a link that leads to it, or because it is the same file on disk under another name."""
    file_id = _file_id(resolved)
    for home in _axon_homes():
        rel = _below(home, resolved)
        if rel:
            name = "/".join(map(fold, rel) if folds_case(home) else rel)
            kind = storage.secret_home_kind(name)
            if kind == "always" or (kind == "keyed" and storage.holds_key(resolved)):
                return f".axon/{name}"
        for name in (*storage.SECRET_HOME_FILES, *storage.SECRET_HOME_DIRS, *storage.KEYED_HOME_FILES):
            store = home / name
            same = file_id is not None and _file_id(store) == file_id
            if not same and (store.is_symlink() or "/" in name):        # the store itself may be a link, even a broken one
                same = _below(_real(store), resolved) is not None
            if same and (name not in storage.KEYED_HOME_FILES or storage.holds_key(resolved)):
                return f".axon/{name}"
    return None


def _is_system_path(resolved: Path) -> bool:
    return any(is_within(d, resolved) for d in system_dirs())


def outside_allowlist() -> list[Path]:
    """Locations outside the workspace that may be *read* without a jail error."""
    return [_axon_home()]


# Extra working directories (``/add-dir``, ``--add-dir``, ``permissions.additionalDirectories``).
# They are treated exactly like the workspace by the jail: readable and writable.
_ADDITIONAL_DIRS: list[Path] = []


def add_additional_dir(path: str | Path) -> Path:
    """Register an extra working directory for this process (idempotent). Returns the resolved path."""
    p = _real(path)
    if not any(_norm(p) == _norm(d) for d in _ADDITIONAL_DIRS):
        _ADDITIONAL_DIRS.append(p)
    return p


def remove_additional_dir(path: str | Path) -> bool:
    p = _norm(_real(path))
    before = len(_ADDITIONAL_DIRS)
    _ADDITIONAL_DIRS[:] = [d for d in _ADDITIONAL_DIRS if _norm(d) != p]
    return len(_ADDITIONAL_DIRS) != before


def additional_dirs(extra: list[str | Path] | tuple[str | Path, ...] | None = None) -> list[Path]:
    """Registered extra dirs plus ``extra`` (e.g. ``settings.additional_dirs``), de-duplicated."""
    out: list[Path] = []
    seen: set[str] = set()
    for d in list(_ADDITIONAL_DIRS) + [_real(x) for x in (extra or []) if str(x).strip()]:
        key = _norm(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def in_additional_dir(path: str | Path, extra: list[str | Path] | tuple[str | Path, ...] | None = None) -> bool:
    return any(is_within(d, path) for d in additional_dirs(extra))


def clean_path_arg(raw: str) -> str:
    """A model-supplied path the way the file tools read it: surrounding quotes removed and a ``file://`` URI
    turned into its path. The permission checks use the same form, so they judge the file the tool opens."""
    s = str(raw).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
    if s.startswith("file://"):
        from urllib.parse import unquote, urlparse
        s = unquote(urlparse(s).path)
        if os.name == "nt" and len(s) >= 3 and s[0] == "/" and s[2] == ":":
            s = s[1:]
    return s


def _expand(raw: str | Path) -> Path:
    """``Path(raw).expanduser()`` that keeps an unknown ``~user`` literal, as a shell does, instead of raising."""
    p = Path(str(raw).strip())
    try:
        return p.expanduser()
    except RuntimeError:
        return p


def credential_location(raw: str | Path, root: Path | None = None) -> str | None:
    """The credential component (".ssh", ".aws", ".axon/.env", ...) ``raw`` points into, else None."""
    p = _expand(raw)
    if not p.is_absolute() and root is not None:
        p = Path(root) / p
    try:
        return _is_credential_path(_real(p))
    except (OSError, ValueError):
        return None


def axon_secret_files(home: Path) -> list[Path]:
    """The secret files and folders that exist in an Axon home, temporary and backup copies included."""
    found = [home / n for n in (*storage.SECRET_HOME_FILES, *storage.SECRET_HOME_DIRS)]
    found += [home / n for n in storage.KEYED_HOME_FILES if storage.holds_key(home / n)]
    folds = folds_case(home)
    for folder in ("", "plugins", "state"):
        try:
            names = os.listdir(home / folder)
        except OSError:
            continue
        for name in names:
            p = home / folder / name
            shown = fold(name) if folds else name
            kind = storage.secret_home_kind(f"{folder}/{shown}" if folder else shown)
            if p not in found and (kind == "always" or (kind == "keyed" and storage.holds_key(p))):
                found.append(p)
    return [p for p in found if os.path.lexists(p)]


def credential_stores() -> list[Path]:
    """Credential files and directories that exist on this machine."""
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    names = sorted(n for n in _CREDENTIAL_PARTS if n.startswith("."))
    stores = [home / n for n in names] if home is not None else []
    stores.extend(home / a / b for a, b in sorted(_CREDENTIAL_PAIRS)) if home is not None else None
    return [s for s in stores if s.exists()] + [s for h in _axon_homes() for s in axon_secret_files(h)]


def stores_inside(folder: Path) -> list[tuple[str, ...]]:
    """The credential stores below a folder, each as its path parts relative to it."""
    root = _real(folder)
    out = [_below(root, _real(s.parent) / s.name) for s in credential_stores()]
    return list(dict.fromkeys(rel for rel in out if rel))


def store_test(folder: Path) -> Callable[[Path], bool] | None:
    """A quick test for "is this path below the resolved ``folder`` a credential store?", or None when it holds none."""
    stores = stores_inside(folder)
    if not stores:
        return None
    key = fold if folds_case(folder) else str
    known = {tuple(map(key, folder.joinpath(*rel).parts)) for rel in stores}
    return lambda p: tuple(map(key, p.parts)) in known


def search_exclusions(folder: Path) -> list[str]:
    """ripgrep arguments that keep a search of ``folder`` out of the credential stores inside it."""
    args: list[str] = []
    for rel in stores_inside(folder):
        name = "".join("\\" + c if c in "\\*?[]{}!" else c for c in "/".join(rel))
        args += ["--iglob", f"!/{name}"]
    return args


def holds_credentials(raw: str | Path, root: Path | None = None, hidden: bool = True) -> str | None:
    """The credential store a directory contains, for commands that read a whole tree (``grep -r``, ``tar``).
    ``hidden=False`` leaves out stores below a dot name, for commands that skip those."""
    p = _expand(raw)
    if not p.is_absolute() and root is not None:
        p = Path(root) / p
    try:
        if not p.is_dir():
            return None
        for rel in stores_inside(p):
            if hidden or not any(part.startswith(".") for part in rel):
                in_axon = any(_below(h, _real(p) / Path(*rel)) for h in _axon_homes())
                return f".axon/{rel[-1]}" if in_axon else rel[-1]
    except OSError:
        return None
    return None


def is_protected_path(raw: str | Path, root: Path | None = None) -> str | None:
    """Return a reason string when ``raw`` points at a credential store or system dir."""
    p = _expand(raw)
    if not p.is_absolute() and root is not None:
        p = Path(root) / p
    resolved = _real(p)
    part = _is_credential_path(resolved)
    if part:
        return f"protected credential location '{part}'"
    if _is_system_path(resolved):
        return "protected system directory"
    return None


# Writes here are never auto-approved except in bypass mode: repository state, tool configuration and
# files a shell or build tool runs on its own.
PROTECTED_WRITE_DIRS = frozenset({".git", ".vscode", ".idea", ".husky", ".cargo", ".devcontainer", ".yarn", ".mvn", ".axon", ".claude"})
PROTECTED_WRITE_FILES = frozenset({
    ".gitconfig", ".gitmodules", ".bashrc", ".bash_profile", ".bash_login", ".bash_aliases", ".bash_logout", ".zshrc", ".zprofile",
    ".zshenv", ".zlogin", ".zlogout", ".profile", ".envrc", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pnp.cjs", ".pnp.loader.mjs",
    ".pnpmfile.cjs", "bunfig.toml", ".bunfig.toml", ".bazelrc", ".bazelversion", ".bazeliskrc", ".pre-commit-config.yaml",
    "lefthook.yml", "lefthook.yaml", ".lefthook.yml", ".lefthook.yaml", "gradle-wrapper.properties", "maven-wrapper.properties",
    ".devcontainer.json", ".ripgreprc", "pyrightconfig.json", ".mcp.json", ".claude.json", ".axon.json",
})


def _protected_exception(parts: list[str], i: int) -> bool:
    """Axon's own working files under .axon: worktrees, plan files, and Markdown memory."""
    rest = parts[i + 1:]
    if rest[:1] in (["worktrees"], ["plans"], ["jobs"]):
        return True
    return bool(rest) and rest[-1].endswith(".md") and ("agent-memory" in rest or "memory" in rest)


def protected_write(raw: str | Path, root: Path | None = None) -> str | None:
    """The protected directory or file a write would touch, else None. Checks the requested path and what it resolves to."""
    p = _expand(raw)
    if not p.is_absolute() and root is not None:
        p = Path(root) / p
    for candidate in (Path(os.path.normpath(str(p))), _real(p)):
        parts = [fold(x) for x in candidate.parts] if IS_WINDOWS else list(candidate.parts)
        last = len(parts) - 1
        if last < 0:
            continue
        hit = named(candidate, last, PROTECTED_WRITE_FILES)
        if hit:
            return hit
        for i in range(last):
            if named(candidate, i, {".config"}) and named(candidate, i + 1, {"git"}):
                return ".config/git"
            part = named(candidate, i, PROTECTED_WRITE_DIRS)
            if part and not (part in (".axon", ".claude") and _protected_exception(parts, i)):
                return part
    return None


def is_network_path(raw: str | Path) -> bool:
    """A path whose lookup can contact another computer: a UNC share, or a /net automount."""
    s = str(raw).strip()
    if s.startswith("\\\\") or (IS_WINDOWS and s.startswith("//") and not s.startswith("//?")):
        return True
    return s == "/net" or s.startswith("/net/")


def critical_removal_targets(workspace: Path, extra_dirs: list[Path] | None = None) -> tuple[list[str], list[str]]:
    """(paths whose removal is critical, directories where only a glob below them is)."""
    home = _real(Path.home())
    ws = _real(workspace)
    exact = [str(home), str(ws)] + [str(x) for x in ws.parents]
    globs = [str(_real(d)) for d in (extra_dirs or [])]
    return list(dict.fromkeys(exact)), globs


def too_broad_for_workspace(raw: str | Path) -> str | None:
    """A plain reason when ``raw`` is the filesystem root or the home folder itself (a project lives inside them)."""
    try:
        p = _real(_expand(raw))
    except Exception:
        return None
    if p.parent == p:
        return "That is the whole disk, which is too broad to work in. Pick a project folder instead."
    try:
        if any(same_place(p, home) for home in (_real(Path.home()), _real(os.path.expanduser("~")))):
            return "That is your home folder, which is too broad to work in. Pick a project folder inside it instead."
    except Exception:
        pass
    return None


def resolve_in_workspace(
    root: Path,
    raw: str | Path,
    allow_git_read: bool = False,
    allow_outside: bool = True,
) -> Path:
    """
    Resolve ``raw`` against the workspace ``root``.

    Raises PermissionDenied for credential stores, OS system directories, ``.git``
    internals (unless ``allow_git_read``) and - when ``allow_outside`` is False -
    for anything outside the workspace that is not on the read allowlist.
    The PermissionEngine asks the user before tools touch outside paths, so tools
    that run after an approval may keep the default ``allow_outside=True``.
    """
    root_resolved = _real(root)
    p = _expand(raw)
    if not p.is_absolute():
        p = root_resolved / p
    resolved = _real(p)

    if _is_system_path(resolved):
        raise PermissionDenied(f"Access to system path '{raw}' is blocked.")

    part = _is_credential_path(resolved)
    if part:
        raise PermissionDenied(f"Path '{raw}' accesses protected component '{part}'.")

    if not allow_git_read:
        if any(named(resolved, i, {".git"}) for i in range(len(resolved.parts))):
            raise PermissionDenied(f"Path '{raw}' accesses protected component '.git'.")

    if not allow_outside and not is_within(root_resolved, resolved) and not in_additional_dir(resolved):
        if not any(is_within(a, resolved) for a in outside_allowlist()):
            raise PermissionDenied(f"Path '{raw}' is outside the workspace {root_resolved}.")

    return resolved


def is_in_workspace(root: Path, raw: str | Path) -> bool:
    """Check that a path resolves inside the workspace root and is not protected."""
    try:
        resolve_in_workspace(root, raw, allow_outside=False)
    except PermissionDenied:
        return False
    except Exception:
        return False
    raw_p = _expand(raw)
    target = raw_p if raw_p.is_absolute() else Path(root) / raw_p
    return is_within(root, target) or in_additional_dir(target)
