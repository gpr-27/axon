"""One background service per ``AXON_HOME`` that the terminal, the page, a phone and Chrome attach to.

It is the dashboard server (:class:`~axon.features.dashboard.DashServer`) in a process of its own, so it has the same
sessions, event numbers, approvals and crash recovery. It listens on 127.0.0.1 only (phone access is the page's own,
paired, listener). ``run/daemon.lock`` is held for its whole life: the lock, not a pid, proves it is alive.
``run/daemon.json`` says where it listens; a client believes it only after the server proves that it knows the sign-in
key of this ``AXON_HOME``. Nothing is ever signalled by pid. See docs/engineering/ARCHITECTURE.md."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import axon
from axon import storage
from axon.features import dashboard as dash
from axon.features.dash_common import DashError

PROTOCOL = 1


def run_dir() -> Path:
    return storage.axon_home() / "run"


def info_file() -> Path:
    return run_dir() / "daemon.json"


def log_file() -> Path:
    return run_dir() / "daemon.log"


def proof(key: str, nonce: str, port: int) -> str:
    """What only a server of this AXON_HOME can say. The port is part of it, so an answer cannot be passed on from another."""
    return hmac.new(key.encode(), f"axon-daemon:{nonce}:{port}".encode(), hashlib.sha256).hexdigest()


def seal_mark(key: str, nonce: str) -> str:
    """Which passphrase this process encrypts with, sayable only to someone who has the sign-in key. Empty: none."""
    from axon.session.crypto import passphrase
    secret = passphrase()
    return hmac.new(key.encode(), f"axon-daemon-seal:{nonce}:{secret}".encode(), hashlib.sha256).hexdigest() if secret else ""


def lock() -> int | None:
    """The descriptor that holds the daemon's lock, or None when a daemon holds it already."""
    run_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(run_dir() / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def locked() -> bool:
    fd = lock()
    if fd is None:
        return True
    os.close(fd)
    return False


# ─── the server ───

class _Handler(dash._Handler):
    """The dashboard's requests, and ``/daemon/*`` for this computer only."""
    server: "DaemonServer"

    def do_GET(self) -> None:  # noqa: N802
        u = urlsplit(self.path)
        if u.path != "/daemon/hello":
            return super().do_GET()
        if not self._host_ok():
            return
        if self._lan:
            return self._err(404, "not found")
        nonce = parse_qs(u.query).get("nonce", [""])[-1][:128]
        key = self.server.signins.key()
        self._private({"proof": proof(key, nonce, self.server.port), "seal": seal_mark(key, nonce), "boot_id": self.server.core.boot_id,
                       "pid": os.getpid(), "version": axon.__version__, "protocol": PROTOCOL})

    def do_POST(self) -> None:  # noqa: N802
        route = urlsplit(self.path).path
        if not route.startswith("/daemon/"):
            return super().do_POST()
        if not self._host_ok():
            return
        try:
            if self._lan:
                return self._err(404, "not found")
            if not self._cookie_ok():
                return self._err(401, "missing or invalid dashboard cookie")
            if not self._origin_ok() or not self._key_ok({}):
                return
            body = self._body()
            srv = self.server
            if route == "/daemon/status":
                self._json(200, srv.status())
            elif route == "/daemon/link":
                self._private({"url": srv.open_url})
            elif route == "/daemon/chat":
                self._json(200, srv.open_chat(str(body.get("workspace") or ""), str(body.get("resume") or "")))
            elif route == "/daemon/shutdown":
                busy = srv.status()["busy"]
                if busy and body.get("force") is not True:
                    return self._err(409, f"{busy} chat(s) are still working. Stop them first, or use: axon daemon stop --force")
                self._json(200, {"ok": True})
                threading.Thread(target=srv.shutdown, daemon=True).start()
            else:
                self._err(404, "not found")
        except DashError as e:
            self._err(e.status, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._err(500, f"internal error ({type(e).__name__}: {str(e)[:200]})")


class DaemonServer(dash.DashServer):
    chrome_port = 0

    def __init__(self, port: int, workspace: Path) -> None:
        super().__init__(port, workspace, None)
        self.RequestHandlerClass = _Handler

    def status(self) -> dict[str, Any]:
        chats = [{"session": rt.session_id, "workspace": str(rt.workspace), "busy": rt.busy} for rt in self.all_runtimes()]
        return {"version": axon.__version__, "pid": os.getpid(), "port": self.port, "uptime": round(time.time() - self.started_at),
                "chats": chats, "busy": sum(c["busy"] for c in chats), "requests": len(self.core.requests()), "chrome_port": self.chrome_port}

    def open_chat(self, workspace: str, resume: str) -> dict[str, Any]:
        """The chat a client attaches to: a stored one (``"latest"``: the newest of the folder) or a new one in *workspace*."""
        from axon.permissions.paths import is_protected_path
        ws = Path(workspace).expanduser().resolve() if workspace else self.workspace
        if not ws.is_dir() or is_protected_path(ws):
            raise DashError("Axon cannot work in that folder.", 400)
        if resume == "latest":
            from axon.session.store import SessionStore
            resume = SessionStore(ws).latest() or ""
            if not resume:
                raise DashError("No conversation found to continue.", 404)
        rt = self._open_runtime(resume) if resume else None
        if rt is None:
            if resume:
                resume = dash.SessionIndex(ws).lookup(resume).id
            with self.lock:
                build = self.builds.setdefault(resume or f"new:{ws}", threading.Lock())
            with build:                                    # two clients that resume one chat get one agent
                rt = self._open_runtime(resume) if resume else None
                if rt is None:
                    rt = self._build_runtime(ws, resume or None)
                    with self.lock:
                        self.rts[rt.key] = rt
        return rt.state()


def serve(port: int, workspace: Path, chrome: bool) -> int:
    """Run the daemon in this process until it is told to stop."""
    held = lock()
    if held is None:
        sys.stderr.write("axon daemon: one is running already.\n")
        return 0
    restore_gates: Any = None
    bridge: Any = None
    try:
        server = DaemonServer(port, workspace)             # opens the database and cleans up after a crash
        restore_gates = dash._configure_gates()
        dash._start_scheduler()
        ignore_signals, restore_signals = dash._stop_on_signals()
        try:
            if chrome:
                from axon.features import browser_bridge
                try:
                    bridge = browser_bridge.host_bridge(daemon=server)
                    server.chrome_port = bridge.server_address[1] if bridge else 0
                except Exception as e:                     # Chrome is extra: the daemon runs without it
                    sys.stderr.write(f"axon daemon: Axon in Chrome is not hosted: {e}\n")
            from axon.features.browser_bridge import _write_private
            _write_private(info_file(), json.dumps({"pid": os.getpid(), "port": server.port, "boot_id": server.core.boot_id,
                                                          "version": axon.__version__, "protocol": PROTOCOL, "started": time.time()}))
            sys.stderr.write(f"axon daemon {axon.__version__} on 127.0.0.1:{server.port} (pid {os.getpid()})\n")
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            ignore_signals()
            if bridge is not None:
                bridge.shutdown()
            info_file().unlink(missing_ok=True)            # ours: only the lock holder writes it
            server.phone.stop()
            server.shutdown_runs()
            server.server_close()
            restore_signals()
        return 0
    finally:
        if restore_gates:
            restore_gates()
        os.close(held)


# ─── from outside ───

def start(port: int = 0, workspace: Path | None = None, chrome: bool = True, wait: float = 20.0) -> Any:
    """A client of the running daemon, starting one if there is none. Raises DaemonError."""
    from axon.runtime.client import DaemonError, connect
    def usable(found: Any) -> Any:
        if not found.same_passphrase:                     # it would save this chat in plain text, or under another key
            raise DaemonError("The running daemon was not started with your AXON_SESSION_PASSPHRASE, so nothing was sent to it. "
                              "Run `axon daemon stop` and try again.")
        return found

    client = connect()
    if client is not None:
        if client.version == axon.__version__:
            return usable(client)
        try:                                              # an older one: replaced when it has nothing to do
            client.post("/daemon/shutdown", {})
            _wait_unlocked()
        except DaemonError:
            return usable(client)
    run_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    cmd = [sys.executable, "-m", "axon", "daemon", "run", "--port", str(port), "--workspace", str(workspace or Path.cwd())]
    with os.fdopen(os.open(log_file(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
        offset = log.tell()
        proc = subprocess.Popen(cmd if chrome else [*cmd, "--no-chrome"], cwd=str(Path.home()), stdout=log, stderr=log, **kwargs)
    end = time.monotonic() + wait
    while time.monotonic() < end:
        client = connect()
        if client is not None:
            return usable(client)
        if proc.poll() not in (None, 0):                   # 0: another starter was faster; wait for that one
            break
        time.sleep(0.1)
    said = log_file().read_bytes()[offset:].decode("utf-8", "replace").strip()[-800:]
    raise DaemonError(f"The daemon did not start. {said or f'See {log_file()}'}")


def _wait_unlocked(seconds: float = 30.0) -> bool:
    end = time.monotonic() + seconds
    while locked():
        if time.monotonic() > end:
            return False
        time.sleep(0.1)
    return True


def stop(force: bool = False) -> str:
    from axon.runtime.client import DaemonError, connect
    client = connect()
    if client is None:
        if locked():
            raise DaemonError(f"A daemon holds the lock but does not answer. See {log_file()}, then end that process yourself.")
        info_file().unlink(missing_ok=True)
        return "No daemon is running."
    client.post("/daemon/shutdown", {"force": force})
    if not _wait_unlocked():
        return "The daemon is still finishing its work."
    return "Daemon stopped."


def open_page(argv: list[str]) -> int:
    """``axon dash --daemon``: the page of the background service."""
    p = argparse.ArgumentParser(prog="axon dash --daemon")
    p.add_argument("--no-open", action="store_true")
    p.add_argument("--workspace")
    p.add_argument("--port", type=int, default=0)
    args = p.parse_args(argv)
    from axon.runtime.client import DaemonError
    try:
        url = start(args.port, Path(args.workspace).resolve() if args.workspace else None).post("/daemon/link", {})["url"]
    except DaemonError as e:
        sys.stderr.write(f"axon dash: {e}\n")
        return 1
    opened = False if args.no_open else dash.open_browser(url)
    print(f"Axon dashboard: {url}\n  " + ("Opened in your browser." if opened else "Open that URL in a browser on this machine.")
          + "\n  It keeps running when you close this terminal. Stop it with: axon daemon stop")
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="axon daemon", description="One background service that terminal, web, phone and Chrome attach to.")
    p.add_argument("action", choices=["start", "stop", "status", "run"], help="run: stay in this terminal")
    p.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (default: any free one)")
    p.add_argument("--workspace", help="Project the page shows first (default: current directory)")
    p.add_argument("--no-chrome", action="store_true", help="Do not host Axon in Chrome")
    p.add_argument("--force", action="store_true", help="stop: also when chats are working")
    args = p.parse_args(argv)
    ws = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd()
    from axon.runtime.client import DaemonError, connect
    try:
        if args.action == "run":
            return serve(args.port, ws, not args.no_chrome)
        if args.action == "stop":
            print(stop(args.force))
            return 0
        client = start(args.port, ws, not args.no_chrome) if args.action == "start" else connect()
        if client is None:
            print("A daemon holds the lock but does not answer." if locked() else "No daemon is running.")
            return 1
        s = client.post("/daemon/status", {})
    except (DaemonError, OSError) as e:
        sys.stderr.write(f"axon daemon: {e}\n")
        return 1
    print(f"Daemon {s['version']} is running on 127.0.0.1:{s['port']} (pid {s['pid']}).")
    print(f"  chats: {len(s['chats'])}, working: {s['busy']}, waiting for your answer: {s['requests']}")
    print(f"  Axon in Chrome: {'port ' + str(s['chrome_port']) if s['chrome_port'] else 'not hosted here'}")
    print("  Attach: axon --daemon    Page: axon dash --daemon    Stop: axon daemon stop")
    return 0
