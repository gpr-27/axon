"""
Shell children on record, so that a later Axon process can recognise and stop the ones a crash left behind.

Every shell command gets ``<session folder>/children/<pid>-<ms>.json`` with its process group and the start time the
operating system reports for it. A pid alone proves nothing: the system hands the number to another program once the
first one has ended. A pid together with its start time does, and as long as one recorded process of a group is alive
the group's number cannot have been given to anyone else. Nothing here sends a signal without that proof.

A record is removed when its command has ended and nothing of its group is left. Records of background shells stay
while the Axon process that started them runs, because they lead to the shell's saved output.
"""
from __future__ import annotations

import functools
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

FOLDER = "children"
MAX_COMMAND_CHARS = 500


# ── who a pid belongs to ──
@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    pgid: int
    started: str        # opaque: equal for the same process, different for another one with the same pid


if sys.platform == "darwin":
    import ctypes

    class _BsdInfo(ctypes.Structure):       # struct proc_bsdinfo, <sys/proc_info.h>
        _fields_ = [("head", ctypes.c_uint32 * 12), ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
                    ("nfiles", ctypes.c_uint32), ("pgid", ctypes.c_uint32), ("pjobc", ctypes.c_uint32),
                    ("tdev", ctypes.c_uint32), ("tpgid", ctypes.c_uint32), ("nice", ctypes.c_int32),
                    ("start_s", ctypes.c_uint64), ("start_us", ctypes.c_uint64)]

    @functools.lru_cache(maxsize=1)
    def _libproc() -> Any:
        return ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)

    def process_info(pid: int) -> ProcessInfo | None:
        """The live process with this pid, or None (gone, or ended and not yet collected by its parent)."""
        info = _BsdInfo()
        size = ctypes.sizeof(info)
        if pid <= 0 or _libproc().proc_pidinfo(pid, 3, ctypes.c_uint64(0), ctypes.byref(info), size) != size:   # PROC_PIDTBSDINFO
            return None
        return ProcessInfo(pid, int(info.pgid), f"{info.start_s}.{info.start_us:06d}")

    def group_members(pgid: int) -> list[ProcessInfo]:
        """The live processes of a process group."""
        buf = (ctypes.c_int32 * 4096)()
        got = _libproc().proc_listpids(2, ctypes.c_uint32(pgid), buf, ctypes.sizeof(buf))                       # PROC_PGRP_ONLY
        found = (process_info(p) for p in buf[:max(0, got) // 4] if p)
        return [i for i in found if i is not None and i.pgid == pgid]

elif sys.platform == "win32":
    def process_info(pid: int) -> ProcessInfo | None:
        """The live process with this pid, or None. Windows has no process groups: the pid stands in for one."""
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid) if pid > 0 else 0     # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            times = [ctypes.c_ulonglong() for _ in range(4)]
            code = ctypes.c_ulong(0)
            if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                return None
            if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:    # STILL_ACTIVE
                return None
            return ProcessInfo(pid, pid, str(times[0].value))
        finally:
            kernel.CloseHandle(handle)

    def group_members(pgid: int) -> list[ProcessInfo]:
        info = process_info(pgid)
        return [info] if info is not None else []

else:
    @functools.lru_cache(maxsize=1)
    def _boot_id() -> str:
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except OSError:
            return ""

    def process_info(pid: int) -> ProcessInfo | None:
        """The live process with this pid, or None. The start time counts from boot, so the boot is part of it."""
        try:
            stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return None
        rest = stat.rpartition(")")[2].split()     # the name in front may hold spaces and brackets
        if len(rest) < 20 or rest[0] in ("Z", "X"):
            return None
        return ProcessInfo(int(pid), int(rest[2]), f"{_boot_id()}:{rest[19]}")

    def group_members(pgid: int) -> list[ProcessInfo]:
        try:
            pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
        except OSError:
            return []
        return [i for i in map(process_info, pids) if i is not None and i.pgid == pgid]


_me: ProcessInfo | None = None


def this_process() -> tuple[int, str]:
    """(pid, start time) of this process."""
    global _me
    if _me is None or _me.pid != os.getpid():
        _me = process_info(os.getpid()) or ProcessInfo(os.getpid(), 0, "")
    return _me.pid, _me.started


def same_process_alive(pid: int, started: str) -> bool:
    """True while the very process that had this pid and start time runs. Without a recorded start time any process
    with the pid counts, so that an unknown owner is never declared dead."""
    info = process_info(pid)
    return info is not None and (not started or info.started == started)


# ── records ──
@dataclass
class Child:
    path: Path
    id: str = ""                    # the shell id for BashOutput, "" for a foreground command
    kind: str = "foreground"        # foreground | background
    command: str = ""
    pid: int = 0
    pgid: int = 0
    started: str = ""
    started_at: float = 0.0
    owner_pid: int = 0
    owner_started: str = ""
    host: str = ""
    log: str = ""
    ended_at: float = 0.0           # when the command itself ended; its group may live on
    exit_code: int | None = None
    left: list[list[Any]] = field(default_factory=list)     # [pid, start time] of what the command left running
    output_total: int = 0           # characters of output, and how many of them BashOutput has returned
    output_read: int = 0

    def save(self) -> bool:
        data = asdict(self)
        data.pop("path")
        tmp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False            # a read-only or full disk must not stop the command; it just has no record

    def remove(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass                    # already gone, or a read-only folder: a stale record is recognised as such later

    def alive(self) -> list[ProcessInfo]:
        """The recorded processes that still run, each one proven by its start time."""
        known = [(self.pid, self.started)] + [(int(p), str(s)) for p, s in self.left]
        found = [(process_info(p), s) for p, s in known if p > 0 and s]
        return [i for i, s in found if i is not None and i.started == s and i.pgid == self.pgid]

    def owner_alive(self) -> bool:
        return same_process_alive(self.owner_pid, self.owner_started)

    @property
    def mine(self) -> bool:
        return (self.owner_pid, self.owner_started) == this_process()

    def finish(self, code: int | None) -> None:
        """The command ended. A foreground record goes away unless the command left something running."""
        self.exit_code, self.ended_at = code, time.time()
        self.left = [[i.pid, i.started] for i in group_members(self.pgid) if i.pid != self.pid]
        if self.kind == "foreground" and not self.left:
            self.remove()
        else:
            self.save()


def record(session_folder: Path, proc: subprocess.Popen[Any], command: str, kind: str = "foreground", shell_id: str = "",
           log: str = "") -> Child:
    """Note a child that was started in its own process group."""
    info = process_info(proc.pid)
    now = time.time()
    owner_pid, owner_started = this_process()
    child = Child(Path(session_folder) / FOLDER / f"{proc.pid}-{int(now * 1000)}.json", id=shell_id, kind=kind,
                  command=command[:MAX_COMMAND_CHARS], pid=proc.pid, pgid=proc.pid, started=info.started if info else "",
                  started_at=now, owner_pid=owner_pid, owner_started=owner_started, host=socket.gethostname(), log=log)
    child.save()
    return child


_NAMES = frozenset(f.name for f in fields(Child)) - {"path"}


def load(session_folder: Path) -> list[Child]:
    """The records of a session, oldest first."""
    out: list[Child] = []
    for path in sorted((Path(session_folder) / FOLDER).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            child = Child(path, **{k: v for k, v in data.items() if k in _NAMES})
            child.pid, child.pgid, child.owner_pid = int(child.pid), int(child.pgid), int(child.owner_pid)
            child.left = [[int(p), str(s)] for p, s in child.left]
        except (OSError, ValueError, TypeError, AttributeError):
            continue                # unreadable: it proves nothing, so nothing is done with it
        out.append(child)
    return sorted(out, key=lambda c: c.started_at)


# ── orphans ──
def find_orphans(session_folder: Path, include_detached: bool = False) -> list[Child]:
    """Children that still run although the Axon process that started them is gone.

    A command that had ended by itself and left a program running on purpose (``nohup server &``) is only listed with
    ``include_detached``. Records with nothing left to stop are removed on the way."""
    out = []
    for child in load(session_folder):
        if child.owner_alive():
            continue
        if not child.alive():
            if child.host == socket.gethostname():      # a shared folder: another machine's record is not ours to judge
                child.remove()
        elif include_detached or not child.ended_at:
            out.append(child)
    return out


def stop(child: Child, grace: float = 1.0) -> bool:
    """End a recorded child and its process group. False when it is still running afterwards; True also when it had
    already ended. Every signal is preceded by the proof that the group is still the recorded one."""
    if sys.platform == "win32":
        if child.alive():
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)], capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        import signal
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 1.0)):
            if child.pgid <= 1 or child.pgid == os.getpgrp() or not child.alive():
                break
            child.left = [[i.pid, i.started] for i in group_members(child.pgid) if i.pid != child.pid]
            try:
                os.killpg(child.pgid, sig)
            except OSError:
                break               # the group ended in between, or belongs to another user
            deadline = time.monotonic() + wait
            while child.alive() and time.monotonic() < deadline:
                time.sleep(0.02)
    if child.alive():
        child.save()
        return False
    child.remove()
    return True


def stop_orphans(session_folder: Path, include_detached: bool = False, grace: float = 1.0) -> list[Child]:
    """Stop what a crashed Axon process left running in this session. Returns the children that were stopped."""
    found = find_orphans(session_folder, include_detached)
    done: list[Child] = []
    lock = threading.Lock()

    def end(child: Child) -> None:
        if stop(child, grace):
            with lock:
                done.append(child)
    threads = [threading.Thread(target=end, args=(c,), daemon=True) for c in found]     # side by side: one grace period in all
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(done, key=lambda c: c.started_at)


def session_folders(workspace: Path | None = None) -> list[Path]:
    """Session folders that hold child records: of one workspace, or of every project (for a daemon)."""
    from axon import storage
    roots = [storage.sessions_dir(workspace, create=False)] if workspace is not None else \
        sorted((storage.axon_home() / "projects").glob("*/sessions"))
    return [d.parent for root in roots for d in sorted(root.glob(f"*/{FOLDER}"))]
