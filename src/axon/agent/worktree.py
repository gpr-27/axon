"""
Git Worktree Isolation for parallel subagents.
Creates lightweight, isolated worktrees for subagents to safely read and edit
code without colliding with the main working tree or other concurrent subagents.
"""
from __future__ import annotations
import json
import logging
import os
import tempfile
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from axon import childenv
from axon.platform import IS_WINDOWS, rmtree as _rmtree
from typing import Any, Iterator
import subprocess
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Ignored folders that tools make by themselves: losing them with the worktree loses no work.
_CACHES = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules", ".DS_Store"}
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class _NotApplied(Exception):
    pass


def _git(cwd: Path, *args: str, timeout: float = 30, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-c", "core.longpaths=true", *args], cwd=str(cwd), capture_output=True, input=data,
                          timeout=timeout, env=childenv.without_axon_secrets())


def _common_dir(workspace: Path) -> Path:
    raw = _git(workspace, "rev-parse", "--git-common-dir").stdout.decode("utf-8", "replace").strip()
    return (workspace / raw).resolve() if raw else workspace.resolve()


@contextmanager
def _repo_lock(workspace: Path) -> Iterator[None]:
    """One writer per repository, across threads and (where the system has flock) across Axon processes."""
    common = _common_dir(workspace)
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(common), threading.Lock())
    with lock:
        handle = None
        try:
            import fcntl
            handle = open(common / "axon-worktrees.lock", "a")
            fcntl.flock(handle, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass            # no flock here (Windows) or a read-only .git: the thread lock still holds
        try:
            yield
        finally:
            if handle is not None:
                handle.close()


def _names(paths: list[str]) -> str:
    return ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")


def _fold(name: str) -> str:
    """One key for names a file system may treat as the same file (letter case, composed or decomposed accents)."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", name).casefold())


def _respelled(root: Path, name: str, listed: dict[Path, set[str]]) -> bool:
    """True when *name* is on disk only under another spelling, in any of its parts."""
    folder = root
    for part in Path(name).parts:
        if folder not in listed:
            try:
                listed[folder] = set(os.listdir(folder))
            except OSError:
                return False
        if part not in listed[folder]:
            return os.path.lexists(folder / part)
        folder = folder / part
    return False


# A file's state: None (absent), ("link", target), ("file", bytes, executable) or ("dir",).
def _state(path: Path) -> tuple | None:
    if path.is_symlink():
        return ("link", os.fsencode(os.readlink(path)))
    if path.is_dir():
        return ("dir",)
    if not path.exists():
        return None
    return ("file", path.read_bytes(), bool(path.stat().st_mode & 0o100) and not IS_WINDOWS)


def _committed(tree: Path, commit: str, name: str, mode: str) -> tuple | None:
    if mode == "000000":
        return None
    link = mode == "120000"
    res = _git(tree, "cat-file", "blob" if link else "--filters", f"{commit}:{name}")
    if res.returncode != 0:
        raise _NotApplied(f"git could not read {name}: {res.stderr.decode('utf-8', 'replace').strip()}")
    return ("link", res.stdout) if link else ("file", res.stdout, mode == "100755" and not IS_WINDOWS)


def _merge(current: tuple, base: tuple, new: tuple) -> tuple | None:
    """Three-way merge of two edits of one file; None when they overlap or it is not text."""
    if not (current[0] == base[0] == new[0] == "file") or any(b"\0" in s[1][:8000] for s in (current, base, new)):
        return None
    with tempfile.TemporaryDirectory(prefix="axon-merge-") as folder:
        paths = []
        for label, state in (("current", current), ("base", base), ("new", new)):
            path = Path(folder) / label
            path.write_bytes(state[1])
            paths.append(str(path))
        res = _git(Path(folder), "merge-file", "-p", *paths)
    if res.returncode != 0:
        return None
    return ("file", res.stdout, new[2] if new[2] != base[2] else current[2])


def _put(path: Path, state: tuple | None) -> None:
    """Make *path* hold *state*, replacing it in one step so that no file is ever half written."""
    if state is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".axon-apply-{uuid.uuid4().hex[:12]}"
    try:
        if state[0] == "link":
            os.symlink(os.fsdecode(state[1]), temp)
        else:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o777 if state[2] else 0o666)
            with os.fdopen(fd, "wb") as out:
                out.write(state[1])
            if path.is_file() and not path.is_symlink() and not IS_WINDOWS:     # keep the permissions the file had
                mode = path.stat().st_mode & 0o7777
                os.chmod(temp, mode | 0o100 if state[2] else mode & ~0o111)
        os.replace(temp, path)
    finally:
        if temp.is_symlink() or temp.exists():
            temp.unlink()


def _step(root: Path, name: str, state: tuple | None) -> None:
    _put(root / name, state)
    if state is None:                 # like git: folders left empty by a removed file go too
        for parent in (root / name).parents:
            if parent == root or not parent.is_dir() or any(parent.iterdir()):
                break
            parent.rmdir()


def _plan(info: WorktreeInfo, head: str, root: Path) -> list[tuple[str, tuple | None, tuple | None]]:
    """(name, what is there now, what to write) for every file to change; raises when any change cannot be applied."""
    raw = _git(info.worktree_path, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", info.base_commit, head)
    if raw.returncode != 0:
        raise _NotApplied(raw.stderr.decode("utf-8", "replace").strip())
    parts = raw.stdout.decode("utf-8", "surrogateescape").split("\0")
    changes = [(parts[i].lstrip(":").split(), parts[i + 1]) for i in range(0, len(parts) - 1, 2)]
    deleted = {name for meta, name in changes if meta[1] == "000000"}
    plan, problems = [], []
    spelled: dict[str, str] = {}
    for _meta, name in changes:
        for part in (Path(name), *list(Path(name).parents)[:-1]):
            other = spelled.setdefault(_fold(part.as_posix()), part.as_posix())
            if other != part.as_posix():
                problems.append(f"{other} and {part.as_posix()} (names that differ only in letter case or accents)")
    listed: dict[Path, set[str]] = {}
    for meta, name in changes:
        old_mode, new_mode = meta[0], meta[1]
        if "160000" in (old_mode, new_mode):
            problems.append(f"{name} (a submodule or nested repository)")
            continue
        parents = list(Path(name).parents)[:-1]
        if _respelled(root, name, listed):
            problems.append(f"{name} (your folder spells it with other letter case or accents)")
            continue
        if any((root / p).is_symlink() or ((root / p).is_file() and p.as_posix() not in deleted) for p in parents):
            problems.append(f"{name} (part of its folder path is a file or a link in your folder)")
            continue
        base, new = _committed(info.worktree_path, info.base_commit, name, old_mode), _committed(info.worktree_path, head, name, new_mode)
        under_file = any((root / p).is_file() for p in parents)     # a file that becomes a folder in this same change
        current = None if under_file else _state(root / name)
        if current == ("dir",) and all(f.relative_to(root).as_posix() in deleted
                                       for f in (root / name).rglob("*") if f.is_symlink() or not f.is_dir()):
            current = None                        # a folder that becomes a file in this same change
        if current == new:
            continue
        if current == base:
            plan.append((name, current, new))
            continue
        merged = _merge(current, base, new) if current and base and new else None
        if merged is not None:
            plan.append((name, current, merged))
        elif base is None:
            problems.append(f"{name} (you have your own file of that name)")
        else:
            problems.append(f"{name} (it changed in your folder in the same place)")
    if problems:
        raise _NotApplied(f"these would conflict with your files: {_names(list(dict.fromkeys(problems)))}.")
    return sorted(plan, key=lambda step: step[2] is not None)     # deletions first


def _apply(info: WorktreeInfo, head: str) -> int:
    top = _git(info.base_workspace, "rev-parse", "--show-toplevel").stdout.decode("utf-8", "surrogateescape").strip()
    if not top:
        raise _NotApplied("the project folder is no longer a git repository.")
    root = Path(top)
    plan = _plan(info, head, root)
    # The originals are saved first: if this process is killed half-way, they are all still there.
    backup = _common_dir(info.base_workspace) / "axon-apply" / (info.branch_name or info.worktree_path.name).replace("/", "-")
    backup = backup.with_name(f"{backup.name}-{uuid.uuid4().hex[:8]}")    # never over an earlier run's originals
    backup.mkdir(parents=True, exist_ok=True)
    manifest = []
    modes: dict[str, int] = {}
    for i, (name, current, _new) in enumerate(plan):
        if current is not None:
            (backup / str(i)).write_bytes(current[1])
            os.chmod(backup / str(i), 0o600)
            if current[0] == "file":
                modes[name] = (root / name).stat().st_mode & 0o7777
        manifest.append({"path": name, "was": current[0] if current else None, "copy": str(i) if current else None,
                         "mode": modes.get(name)})
    (backup / "manifest.json").write_text(json.dumps({"root": str(root), "worktree": str(info.worktree_path), "files": manifest}),
                                          encoding="utf-8")
    done: list[tuple[str, tuple | None]] = []
    try:
        for name, current, new in plan:
            if _state(root / name) != current:
                raise _NotApplied(f"{name} changed while the changes were being applied.")
            done.append((name, current))
            _step(root, name, new)
        written: dict[Path, set[str]] = {}
        for name, _current, new in plan:           # every file is where and what it should be, or all of it is undone
            there = _state(root / name)
            if new is not None and (there is None or there[:2] != new[:2] or _respelled(root, name, written)):
                raise _NotApplied(f"{name} did not end up as written.")
    except BaseException as e:
        failed = []
        for name, current in reversed(done):
            try:
                _step(root, name, current)
                if name in modes:
                    os.chmod(root / name, modes[name])
            except OSError:
                failed.append(name)
        if failed:
            raise _NotApplied(f"{e}. These could not be restored: {_names(failed)}; their originals are in {backup}.") from e
        _rmtree(backup, ignore_errors=True)
        if isinstance(e, Exception):
            raise _NotApplied(str(e)) from e
        raise
    _rmtree(backup, ignore_errors=True)
    return len(plan)



@dataclass
class WorktreeInfo:
    task_id: str
    worktree_path: Path
    branch_name: str
    base_workspace: Path
    created: bool = False
    by_hook: bool = False       # made by a WorktreeCreate hook (git is not involved; see hook_remove_worktree)
    base_commit: str = ""       # the commit the worktree branched from (what merge_back diffs against)
    workspace: Path | None = None    # where the subagent works: the same folder of the copy as base_workspace is of the repository
    merged_commit: str = ""     # the worktree commit whose changes are in the user's folder


class WorktreeManager:
    """Manages creation, synchronization, and cleanup of git worktrees for subagents."""

    @staticmethod
    def is_git_repo(workspace: Path) -> bool:
        """Check if workspace is a git repository with at least one commit."""
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3, env=childenv.without_axon_secrets(),
            )
            if res.returncode != 0:
                return False
            # Check if there is at least one commit (HEAD exists)
            head_res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3, env=childenv.without_axon_secrets(),
            )
            return head_res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def head_commit(path: Path) -> str:
        """The commit HEAD points at in *path* ('' when git cannot say)."""
        try:
            res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(path), capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=5, env=childenv.without_axon_secrets())
        except Exception:
            return ""
        return res.stdout.strip() if res.returncode == 0 else ""

    @classmethod
    def create_worktree(cls, workspace: Path, task_id: str) -> WorktreeInfo | None:
        """Create an ephemeral worktree for a subagent task."""
        if not cls.is_git_repo(workspace):
            return None

        # Task ids ("sub-1") repeat across sessions and /clear: a unique suffix keeps another session's live
        # worktree from being found "existing" below and wiped.
        clean_id = "".join(c for c in task_id if c.isalnum() or c in ("-", "_")) + f"-{uuid.uuid4().hex[:8]}"
        branch_name = f"axon-subagent-{clean_id}"
        try:
            worktree_dir = worktrees_root(workspace) / clean_id
        except Exception:
            worktree_dir = workspace / ".axon" / "worktrees" / clean_id

        worktree_dir.parent.mkdir(parents=True, exist_ok=True)

        try:
            # Create worktree on a new branch from HEAD
            cmd = ["git", "-c", "core.longpaths=true", "worktree", "add", "-b", branch_name, str(worktree_dir), "HEAD"]
            with _repo_lock(workspace):
                res = subprocess.run(cmd, cwd=str(workspace), capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=60, env=childenv.without_axon_secrets())
            if res.returncode != 0:
                logger.debug(f"Failed to create git worktree: {res.stderr}")
                cls.cleanup_worktree_path(workspace, worktree_dir, branch_name)
                return None

            prefix = _git(workspace, "rev-parse", "--show-prefix").stdout.decode("utf-8", "replace").strip()
            inside = worktree_dir / prefix if prefix else worktree_dir
            inside.mkdir(parents=True, exist_ok=True)
            return WorktreeInfo(
                task_id=task_id,
                worktree_path=worktree_dir,
                branch_name=branch_name,
                base_workspace=workspace,
                created=True,
                base_commit=cls.head_commit(worktree_dir),
                workspace=inside,
            )
        except Exception as e:
            logger.debug(f"Exception creating worktree: {e}")
            cls.cleanup_worktree_path(workspace, worktree_dir, branch_name)   # e.g. git timed out half-way
            return None

    @classmethod
    def get_diff(cls, info: WorktreeInfo) -> str:
        """Return the uncommitted git diff inside the worktree."""
        if not info.created or not info.worktree_path.exists():
            return ""
        try:
            res = subprocess.run(
                ["git", "diff", "HEAD"],
                cwd=str(info.worktree_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5, env=childenv.without_axon_secrets(),
            )
            return res.stdout if res.returncode == 0 else ""
        except Exception:
            return ""

    @classmethod
    def extras(cls, info: WorktreeInfo) -> list[str]:
        """Files in the worktree that a commit cannot hold: ignored ones (caches aside) and anything inside a submodule."""
        found: list[str] = []
        res = _git(info.worktree_path, "status", "--porcelain", "-z", "--ignored", "--untracked-files=normal")
        for entry in res.stdout.decode("utf-8", "surrogateescape").split("\0"):
            if entry.startswith("!! "):
                name = entry[3:]
                if not (set(Path(name).parts) & _CACHES or name.endswith((".pyc", ".pyo"))):
                    found.append(name)
        listed: dict[Path, set[str]] = {}
        for entry in _git(info.worktree_path, "ls-files", "-s", "-z").stdout.decode("utf-8", "surrogateescape").split("\0"):
            if entry and _respelled(info.worktree_path, entry.split("\t", 1)[1], listed):
                found.append(entry.split("\t", 1)[1] + " (renamed only by letter case or accents)")
            if entry.startswith("160000 "):
                name = entry.split("\t", 1)[1]
                folder = info.worktree_path / name
                if folder.is_dir() and any(folder.iterdir()):
                    found.append(name)
        return found

    @classmethod
    def commit_all(cls, info: WorktreeInfo) -> str:
        """Commit whatever is uncommitted in the worktree and make sure its branch holds it. Returns '' or why it failed."""
        try:
            ref = f"refs/heads/{info.branch_name}"
            on = _git(info.worktree_path, "symbolic-ref", "-q", "HEAD").stdout.decode().strip()
            if on and on != ref:                   # the subagent switched to another branch: commit there would move it
                if _git(info.worktree_path, "update-ref", "--no-deref", "HEAD", cls.head_commit(info.worktree_path)).returncode != 0:
                    return "it is on another branch and could not be detached from it"
            if _git(info.worktree_path, "status", "--porcelain", "--untracked-files=all").stdout.strip():
                added = _git(info.worktree_path, "add", "-A", timeout=120)
                if added.returncode != 0:
                    return added.stderr.decode("utf-8", "replace").strip() or "git add failed"
                res = _git(info.worktree_path, "-c", "user.name=Axon", "-c", "user.email=axon@localhost", "-c", "commit.gpgsign=false",
                           "-c", f"core.hooksPath={os.devnull}", "commit", "--no-verify", "-m",
                           f"subagent({info.task_id}): automated modifications", timeout=120)
                if res.returncode != 0 and _git(info.worktree_path, "diff", "--cached", "--quiet").returncode != 0:
                    return (res.stderr or res.stdout).decode("utf-8", "replace").strip() or "git commit failed"
            head = cls.head_commit(info.worktree_path)
            if head and info.branch_name and _git(info.worktree_path, "rev-parse", ref).stdout.decode().strip() != head:
                if _git(info.worktree_path, "merge-base", "--is-ancestor", ref, head).returncode != 0:
                    ref += f"-head-{head[:8]}"          # the branch has commits of its own: leave them where they are
                _git(info.worktree_path, "update-ref", ref, head)
        except Exception as e:  # noqa: BLE001 - the worktree stays as it is, which loses nothing
            return str(e)
        return ""

    @classmethod
    def keep(cls, info: WorktreeInfo) -> str:
        """For a run that did not finish: nothing is applied. Returns where its work is, or '' when it left none."""
        if not info.created or not info.worktree_path.exists():
            return ""
        failed = cls.commit_all(info)
        try:
            extras = cls.extras(info)
            if not failed and not extras and cls.head_commit(info.worktree_path) == info.base_commit:
                return ""
        except Exception as e:  # noqa: BLE001
            failed = failed or str(e)
        note = f"Nothing was applied to your files. Its changes are kept in {info.worktree_path} (branch {info.branch_name})."
        return note + (f" They could not be committed ({failed}); they are there as files." if failed else "")

    @classmethod
    def merge_back(cls, info: WorktreeInfo) -> tuple[bool, str]:
        """
        Put the changes made inside the worktree (committed or not) into the user's folder, all or nothing. The user's
        index is not touched, and a file they changed or own is only written when a three-way merge is clean.
        On False nothing was applied and the worktree still holds everything.
        """
        if not info.created or not info.worktree_path.exists():
            return False, "Worktree does not exist"

        try:
            failed = cls.commit_all(info)
            if failed:
                return False, f"Nothing was applied: the worktree changes could not be committed ({failed})."
            head = cls.head_commit(info.worktree_path)
            extras = cls.extras(info)
            left = (f" Not applied, because git does not record them: {_names(extras)} (in {info.worktree_path})."
                    if extras else "")
            if head == info.base_commit:
                return True, "No changes made in worktree" + (f".{left}" if left else "")
            if _git(info.worktree_path, "merge-base", "--is-ancestor", info.base_commit, head).returncode != 0:
                return False, "Nothing was applied: the worktree was moved to a commit that does not follow the one it started from."
            with _repo_lock(info.base_workspace):
                count = _apply(info, head)
            info.merged_commit = info.base_commit = head      # a resumed run applies only what it does after this
            return True, f"Changes successfully applied to workspace ({count} file{'' if count == 1 else 's'}).{left}"
        except _NotApplied as e:
            return False, f"Nothing was applied: {e}"
        except Exception as e:
            return False, f"Nothing was applied: failed to merge worktree changes: {e}"

    @classmethod
    def cleanup_worktree_path(cls, base_workspace: Path, worktree_path: Path, branch_name: str | None = None) -> None:
        """Clean up worktree directory and branch."""
        try:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(worktree_path)],
                cwd=str(base_workspace),
                capture_output=True,
                timeout=5, env=childenv.without_axon_secrets(),
            )
        except Exception:
            pass

        if worktree_path.exists():
            try:
                _rmtree(worktree_path, ignore_errors=True)
            except Exception:
                pass

        if branch_name:
            try:
                subprocess.run(
                    ["git", "branch", "-D", branch_name],
                    cwd=str(base_workspace),
                    capture_output=True,
                    timeout=5, env=childenv.without_axon_secrets(),
                )
            except Exception:
                pass

    @classmethod
    def cleanup(cls, info: WorktreeInfo) -> bool:
        """Remove the worktree and its branch, but only when nothing in them is missing from the user's folder.
        False when it was left in place."""
        if info.worktree_path.exists():
            try:
                head = cls.head_commit(info.worktree_path)
                if not head or head not in (info.base_commit, info.merged_commit) or cls.extras(info) \
                        or _git(info.worktree_path, "status", "--porcelain", "--untracked-files=all").stdout.strip():
                    return False
                ahead = _git(info.worktree_path, "rev-list", "-n", "1", f"refs/heads/{info.branch_name}", f"^{head}")
                if ahead.stdout.strip():
                    return False
            except Exception:
                return False
        cls.cleanup_worktree_path(info.base_workspace, info.worktree_path, info.branch_name)
        return True


def _worktree_hooks(workspace: Path) -> Any:
    try:
        from axon.hooks import HookManager
        return HookManager(None, workspace)
    except Exception:
        return None


def hook_create_worktree(workspace: Path, name: str) -> WorktreeInfo | None | bool:
    """Create a worktree through a ``WorktreeCreate`` hook, which replaces the git behavior.

    The hook prints the worktree path as the last non-empty line of stdout (an HTTP hook returns
    ``hookSpecificOutput.worktreePath``). Returns ``False`` when no hook is configured, ``None`` when
    the hook failed or gave no usable path, else the :class:`WorktreeInfo`."""
    import re
    hm = _worktree_hooks(workspace)
    if hm is None or not hm.has("WorktreeCreate"):
        return False
    res = hm.run("WorktreeCreate", {"name": name})
    if res.blocked or res.warnings:
        logger.debug("WorktreeCreate hook failed: %s %s", res.message, res.warnings)
        return None
    raw = res.worktree_path
    if not raw:
        for out in res.outputs:
            lines = [re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", ln).strip() for ln in out.splitlines()]
            lines = [ln for ln in lines if ln]
            if lines:
                raw = lines[-1]
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute():
        if any(part in (".", "..") for part in raw.replace("\\", "/").split("/")[1:]):
            return None                     # an absolute path with `.` or `..` segments is refused
    else:
        path = Path(os.path.normpath(workspace / path))
    if not path.is_dir():
        return None
    return WorktreeInfo(task_id=name, worktree_path=path, branch_name="", base_workspace=workspace,
                        created=True, by_hook=True, workspace=path)


def hook_remove_worktree(info: WorktreeInfo) -> bool:
    """Run ``WorktreeRemove`` for a worktree a hook created. True when it counts as removed (hook
    exited 0, or the directory is gone); without such a hook the path is removed like a git worktree."""
    hm = _worktree_hooks(info.base_workspace)
    if hm is None or not hm.has("WorktreeRemove"):
        WorktreeManager.cleanup_worktree_path(info.base_workspace, info.worktree_path, None)
        return not info.worktree_path.exists()
    res = hm.run("WorktreeRemove", {"worktree_path": str(info.worktree_path)})
    return not info.worktree_path.exists() or not (res.blocked or res.warnings)


def worktrees_root(workspace: Path, existing: str | None = None) -> Path:
    """Folder that holds this project's worktrees. ``~/.axon/projects/<key>/worktrees`` normally; on Windows the
    long project key doubles the path and git then fails with "'$GIT_DIR' too big" (260-char limit), so a short
    hashed folder is used instead. A worktree that already exists in the old place keeps being found there."""
    from axon import storage
    legacy = storage.project_dir(workspace) / "worktrees"
    if not IS_WINDOWS or (existing and (legacy / existing / ".git").exists()):
        return legacy
    import hashlib
    return storage.axon_home() / "wt" / hashlib.sha1(storage.project_key(workspace).encode("utf-8")).hexdigest()[:10]


def create_session_worktree(workspace: Path, name: str | None = None) -> WorktreeInfo | None:
    """Worktree for the main session (``axon --worktree [name]``): reused when it already exists,
    otherwise created on branch ``axon/<name>`` from HEAD under ~/.axon/projects/<p>/worktrees/."""
    import re
    import time as _time
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "-", (name or "").strip()).strip("-.") or _time.strftime("wt-%Y%m%d-%H%M%S")
    hooked = hook_create_worktree(workspace, clean)      # a WorktreeCreate hook replaces git
    if hooked is not False:
        return hooked or None
    if not WorktreeManager.is_git_repo(workspace):
        return None
    try:
        wt_dir = worktrees_root(workspace, clean) / clean
    except Exception:
        return None
    branch = f"axon/{clean}"
    if (wt_dir / ".git").exists():
        return WorktreeInfo(task_id=clean, worktree_path=wt_dir, branch_name=branch, base_workspace=workspace, created=False)
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    attempts = (["git", "-c", "core.longpaths=true", "worktree", "add", "-b", branch, str(wt_dir), "HEAD"],
                ["git", "-c", "core.longpaths=true", "worktree", "add", str(wt_dir), branch])
    for cmd in attempts:
        try:
            res = subprocess.run(cmd, cwd=str(workspace), capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=20, env=childenv.without_axon_secrets())
        except Exception as e:
            logger.debug(f"worktree add failed: {e}")
            return None
        if res.returncode == 0:
            return WorktreeInfo(task_id=clean, worktree_path=wt_dir, branch_name=branch, base_workspace=workspace, created=True)
    logger.debug(f"Failed to create session worktree: {res.stderr}")
    return None
