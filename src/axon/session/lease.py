"""Which process is writing a session right now.

Two writers on one session would interleave their histories, so a process holds a lease while the session is
open. A lease from a process that has ended counts as free, so a crash never leaves a session locked.

The lease names the machine by its own id (a host name changes with a rename or another network) and the process by
its pid and start time (a pid is used again for another program). Where the system does not tell one of them, the host
name and the pid alone decide, as they do for leases of older versions, which have neither.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from axon.errors import AxonError

LEASE_FILE = "writer.lease"
LOCK_FILE = "writer.lease.lock"
# A lease without a process start time: its pid was reused when the process now under it began this long after the
# lease was taken. Generous, because the clock may have been set in between.
REUSE_MARGIN_S = 120.0
_CLOCK_WAS_SET = 1_600_000_000.0       # an earlier time comes from a machine whose clock was not set yet
_MAIN_PID_NAMESPACE = "pid:[4026531836]"


class SessionBusyError(AxonError):
    """This process may not write the session: ``holder`` is the live process that has it, or None when another process
    wrote to it after it was opened here, so the history held in memory is out of date."""

    def __init__(self, session_id: str, holder: dict[str, Any] | None = None) -> None:
        self.session_id = session_id
        self.holder = holder
        super().__init__(f"This session is open in {describe(holder)}. Writing from two places would mix their histories."
                         if holder else "This session was changed by another process after it was opened here. "
                                        "Resume it again to continue.")


def describe(holder: dict[str, Any]) -> str:
    return f"the {holder.get('owner') or 'terminal'} (process {holder.get('pid', '?')})"


# ─── which machine, which process ────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def machine_id() -> str:
    """An id of this machine that survives a rename, hashed because the raw one is meant to stay private. "" when the
    system has none. Two containers can share one id while neither sees the other's processes, so there the kernel
    boot, the process namespace and the host name are part of it."""
    raw = ""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        elif sys.platform == "darwin":
            import ctypes
            buf, wait = (ctypes.c_ubyte * 16)(), (ctypes.c_long * 2)(5, 0)      # uuid_t, struct timespec
            if ctypes.CDLL(None).gethostuuid(buf, wait) == 0 and any(buf):
                raw = bytes(buf).hex()
        elif sys.platform.startswith("linux"):
            for name in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                with contextlib.suppress(OSError):
                    raw = raw or Path(name).read_text(encoding="ascii").strip()
            namespace = os.readlink("/proc/self/ns/pid")
            if raw and namespace != _MAIN_PID_NAMESPACE:
                raw = "|".join((raw, _boot_id(), namespace, socket.gethostname()))
    except (OSError, ValueError, AttributeError, ImportError):
        return ""             # the host name decides instead
    return hashlib.sha256(f"axon-lease:{raw}".encode()).hexdigest()[:32] if raw else ""


def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()


class ProcessStart(NamedTuple):
    key: str                  # the same for the whole life of a process, different for the next one with its pid
    epoch: float              # when it started, seconds since 1970
    ended: bool               # it has exited and only waits for its parent to notice


def process_start(pid: int) -> ProcessStart | None:
    """When the process with this pid started. None when the system does not say."""
    try:
        if sys.platform == "win32":
            return _start_windows(pid)
        if sys.platform == "darwin":
            return _start_macos(pid)
        if sys.platform.startswith("linux"):
            return _start_linux(pid)
    except (OSError, ValueError, IndexError, AttributeError, struct.error):
        pass                  # ended meanwhile, or hidden from this user: the pid alone decides
    return None


@functools.lru_cache(maxsize=1)
def _own_key(pid: int) -> str:
    """This process's start key; keyed by pid because a forked child is another process."""
    start = process_start(pid)
    return start.key if start else ""


def _start_linux(pid: int) -> ProcessStart:
    # The program's name comes second, in brackets, and may itself hold spaces and brackets.
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
    ticks = int(fields[19])
    boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text(encoding="ascii").splitlines()
                if line.startswith("btime "))
    return ProcessStart(f"{_boot_id()}:{ticks}", boot + ticks / os.sysconf("SC_CLK_TCK"), fields[0] in "ZX")


def _start_macos(pid: int) -> ProcessStart | None:
    import ctypes
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)                       # CTL_KERN, KERN_PROC, KERN_PROC_PID
    buf = ctypes.create_string_buffer(1024)
    size = ctypes.c_size_t(len(buf))
    if ctypes.CDLL(None).sysctl(mib, 4, buf, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0 or size.value < 44:
        return None
    seconds, micros = struct.unpack_from("<qi", buf.raw, 0)       # struct extern_proc: p_starttime ...
    state, found = struct.unpack_from("<bxxxi", buf.raw, 36)      # ... p_stat, p_pid
    if found != pid:
        return None
    return ProcessStart(f"{seconds}.{micros:06d}", seconds + micros / 1e6, state == 5)      # SZOMB


def _open_process(pid: int) -> tuple[Any, int | None, int]:
    """(kernel32, handle, error code). A private DLL object, so its argument types bind nobody else's calls."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)          # type: ignore[attr-defined]
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    handle = k32.OpenProcess(0x1000, False, pid)                  # PROCESS_QUERY_LIMITED_INFORMATION
    return k32, handle, 0 if handle else ctypes.get_last_error()  # type: ignore[attr-defined]


def _start_windows(pid: int) -> ProcessStart | None:
    import ctypes
    from ctypes import wintypes
    k32, handle, _ = _open_process(pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        created = (times[0].dwHighDateTime << 32) + times[0].dwLowDateTime      # 100 ns steps since 1601
        return ProcessStart(str(created), created / 1e7 - 11_644_473_600, False)
    finally:
        k32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k32, handle, error = _open_process(pid)
        if not handle:
            return error == 5              # ERROR_ACCESS_DENIED: it exists, and belongs to someone else
        try:
            # A process that has ended can still be opened while anything holds a handle to it, so ask for its exit code.
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259       # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True      # exists, owned by someone else
    return True


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _elsewhere(info: dict[str, Any]) -> bool:
    """Was this lease written on another machine?"""
    theirs, ours = info.get("machine"), machine_id()
    if theirs and ours:
        return bool(theirs != ours)
    return info.get("host") != socket.gethostname()


def _pid_of(info: dict[str, Any]) -> int:
    try:
        return int(info.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _is_live(info: dict[str, Any]) -> bool:
    if _elsewhere(info):
        return True      # another machine (shared folder): it cannot be checked, so assume it is running
    pid = _pid_of(info)
    if pid == os.getpid() and info.get("process_start") and info["process_start"] == _own_key(pid):
        return True      # this very process: asked at every append, so without a system call
    if not _pid_alive(pid):
        return False
    now = process_start(pid)
    if now is None:
        return True
    if now.ended:
        return False
    if info.get("process_start"):
        return bool(info["process_start"] == now.key)
    try:
        taken = float(info.get("started") or 0.0)
    except (TypeError, ValueError):
        return True
    return taken < _CLOCK_WAS_SET or now.epoch <= taken + REUSE_MARGIN_S


def is_mine(info: dict[str, Any]) -> bool:
    """Does this (live) lease belong to the running process?"""
    return _pid_of(info) == os.getpid() and not _elsewhere(info)


def folder_for(transcript: Path) -> Path:
    """Where the lease of a transcript lives: its session folder. An old flat ``<id>.jsonl`` shares its folder with
    other sessions, so it gets a hidden one of its own."""
    path = Path(transcript)
    if path.name == "session.jsonl" or path.parent.name == "subagents":
        return path.parent
    return path.parent / f".{path.stem}.lease"


def holder(session_dir: Path) -> dict[str, Any] | None:
    """The live process holding this session (pid, host, owner, started), or None when it is free."""
    info = _read(Path(session_dir) / LEASE_FILE)
    return info if info is not None and _is_live(info) else None


# How many Lease objects of this process are in use per lease file: a page and a chat can share a session, and the
# first of them to close must not take the lease away from the other.
_uses: dict[str, int] = {}
_uses_lock = threading.Lock()


@dataclass
class Lease:
    path: Path
    stored: bool = True       # False when the folder is read-only: nothing could be written, the session works without
    released: bool = False

    def release(self) -> None:
        key = os.path.abspath(self.path)
        with _uses_lock:
            if self.released:
                return
            self.released = True
            _uses[key] = _uses.get(key, 1) - 1
            if _uses[key] > 0:
                return
            del _uses[key]
        if not self.stored or not self.path.parent.is_dir():
            return
        with _exclusive(self.path.parent):       # or another process could take the lease between the look and the delete
            with _uses_lock:
                if key in _uses:
                    return                       # taken again by another thread meanwhile
            info = _read(self.path)
            if info is not None and is_mine(info):
                try:
                    self.path.unlink()
                except OSError:
                    pass                         # stays until this process ends, then counts as free


@contextlib.contextmanager
def _create_lock(folder: Path, wait: float = 15.0, stale_after: float = 10.0) -> Iterator[None]:
    """A mutex made of a file created with O_EXCL, which is atomic on every platform (msvcrt.locking is not reliable
    for this: it gives up after ten tries and a region past the end of an empty file). A lock file older than
    ``stale_after`` seconds belongs to a process that died inside the lock and is removed."""
    path = folder / (LOCK_FILE + ".d")
    deadline = time.time() + wait
    held = False
    while True:
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            held = True
            break
        except (FileExistsError, PermissionError):      # Windows reports a file that is being deleted as PermissionError
            try:
                if time.time() - path.stat().st_mtime > stale_after:
                    path.unlink()
                    continue
            except OSError:
                pass
        except OSError:
            break                                       # a read-only folder: the exclusive create below still decides
        if time.time() > deadline:
            break
        time.sleep(0.01)
    try:
        yield
    finally:
        if held:
            try:
                path.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def _exclusive(folder: Path) -> Iterator[None]:
    """Only one process at a time decides who takes a free or stale lease. Without this, six processes that all saw
    the same dead holder each removed the lease another had just written, and several believed they held it."""
    if sys.platform == "win32":
        with _create_lock(folder):
            yield
        return
    fh = None
    try:
        import fcntl
        fh = open(folder / LOCK_FILE, "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
    except (OSError, ImportError):
        pass          # a read-only folder or a platform without locks: fall back to the exclusive create below
    try:
        yield
    finally:
        if fh is not None:
            fh.close()


def acquire(session_dir: Path, owner: str = "terminal", force: bool = False) -> Lease | None:
    """Take the session for this process. None when another live process holds it. Taking a lease this
    process already holds, or one left by a process that has ended, succeeds. ``force`` takes it from a live process
    too (the user chose to continue here): that process is refused at its next write."""
    folder = Path(session_dir)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return _use(folder / LEASE_FILE, stored=False)
    with _exclusive(folder):
        return acquire_locked(folder, owner, force)


def acquire_locked(folder: Path, owner: str = "terminal", force: bool = False) -> Lease | None:
    """:func:`acquire` for a caller that is already inside ``_exclusive(folder)``."""
    path = folder / LEASE_FILE
    record = json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "owner": owner, "started": time.time(),
                         "machine": machine_id(), "process_start": _own_key(os.getpid())})
    for _ in range(3):
        current = holder(folder)
        if current is not None and not is_mine(current) and not force:
            return None
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue         # another process won the race, or an old lease cannot be removed: look again
        except OSError:
            return _use(path, stored=False)  # a read-only folder must not stop the session from working
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(record)
        return _use(path)
    current = holder(folder)
    if current is not None and not is_mine(current) and not force:
        return None
    return _use(path, stored=False)          # a read-only folder with an old lease in it


def _use(path: Path, stored: bool = True) -> Lease:
    with _uses_lock:
        key = os.path.abspath(path)
        _uses[key] = _uses.get(key, 0) + 1
    return Lease(path, stored)
