"""The background service as a real process, a terminal client of it, and a phone that reaches it over real TLS."""
from __future__ import annotations

import io
import json
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from fake_llm import Recorded, script_from_rules
from phone_client import Phone

from axon.runtime import client as cl


def wait(what: Callable[[], Any], label: str, seconds: float = 40.0) -> Any:
    end = time.monotonic() + seconds
    while True:
        got = what()
        if got:
            return got
        assert time.monotonic() < end, f"timed out waiting for {label}"
        time.sleep(0.05)


def tool_count(req: Recorded) -> int:
    """How many tool results the model has had since the person's last message."""
    k = 0
    for m in reversed(req.messages):
        if m.get("role") == "tool":
            k += 1
        elif m.get("role") == "user":
            break
    return k


def by_word(**turns: list[dict[str, Any]]):
    """A fake model: the word of *turns* found in the last message picks its steps, one per tool result; "Done WORD." ends them."""
    def answer(req: Recorded) -> list[dict[str, Any]]:
        said = req.last_user_text()
        for word, steps in turns.items():
            if word in said:
                k = tool_count(req)
                return [steps[k]] if k < len(steps) else [{"text": f"Done {word}."}]
        return [{"text": "OK, noted."}]
    return script_from_rules(answer)


def bash(command: str) -> dict[str, Any]:
    return {"tool": "Bash", "args": {"command": command, "description": "Run a command"}}


class Service:
    def __init__(self, env: Any) -> None:
        self.env, self.ws = env, env.workspace
        env.trust(env.workspace)
        self.proc: subprocess.Popen[bytes] | None = None
        self.client: cl.Client = None  # type: ignore[assignment]
        self.terms: list[cl.Terminal] = []

    def start(self) -> "Service":
        log = open(self.env.root / "daemon.log", "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "axon", "daemon", "run", "--port", "0", "--no-chrome", "--workspace", str(self.ws)],
                                     cwd=self.env.home, env=self.env.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        log.close()
        self.client = wait(lambda: (c := cl.connect()) and c.get("/api/info") and c, "the daemon", 60)
        return self

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait(20)

    def close(self) -> None:
        for t in self.terms:
            t.closed = True
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.kill()

    # ── a terminal client ──
    def terminal(self, resume: str = "", workspace: Any = None) -> tuple[cl.Terminal, io.StringIO]:
        out = io.StringIO()
        term = cl.Terminal(cl.connect(), out, color=False)
        term.open(str(workspace or self.ws), resume)
        self.terms.append(term)
        threading.Thread(target=term.follow, daemon=True).start()
        return term, out

    def state(self, sid: str) -> dict[str, Any]:
        return self.client.get(f"/api/chat/state?session={sid}&create=0")

    def idle(self, sid: str) -> dict[str, Any]:
        return wait(lambda: (s := self.state(sid)) and not s["busy"] and s, "the turn to end", 90)

    def events(self, sid: str) -> list[dict[str, Any]]:
        return self.client.get(f"/api/session/{sid}/events?tail=1&limit=1000")["events"]

    # ── a phone ──
    def phone(self, name: str = "iPhone", caps: Any = None) -> "RemotePhone":
        link = self.client.post("/api/phone", {"action": "pair", "ip": "127.0.0.1"})["link"]
        p = RemotePhone(link)
        st, w = p.start(link.split("#")[1], name)
        assert st == 200, w
        self.client.post("/api/phone", {"action": "allow", "id": w["id"] if "id" in w else self.client.get("/api/phone")["waiting"][0]["id"]})
        st, head, raw = p.ask("POST", "/pair/wait", {"ticket": w["ticket"]})
        got = json.loads(raw)
        assert st == 200 and got["state"] == "allowed", got
        p.cookie, p.key = head["set-cookie"].split(";")[0].split("=", 1)[1], got["key"]
        p.id = p.cookie.split(".")[0]
        if caps is not None:
            self.client.post("/api/phone", {"action": "caps", "id": p.id, "caps": caps})
        return p


class RemotePhone(Phone):
    """The phone of tests/phone_client.py against a server in another process: pairing is allowed on the computer's side."""

    def __init__(self, link: str) -> None:
        host = link.split("//")[1].split("/")[0]
        self.ip, self.port = host.split(":")[0], int(host.split(":")[1])
        self.cookie = self.key = self.id = ""

    def state(self, sid: str) -> dict[str, Any]:
        st, got = self.json("GET", f"/api/chat/state?session={sid}&create=0")
        assert st == 200, got
        return got

    def send(self, sid: str, text: str, client_id: str | None = None) -> tuple[int, Any]:
        return self.json("POST", "/api/chat/send", {"session": sid, "text": text, **({"client_id": client_id} if client_id else {})})

    def approve(self, sid: str, ask: dict[str, Any], choice: str = "once") -> tuple[int, Any]:
        return self.json("POST", "/api/chat/approval", {"session": sid, "id": ask["id"], "choice": choice, "args_hash": ask.get("args_hash")})


def frames(sock: Any, until: Callable[[list[tuple[int, dict[str, Any]]]], bool], seconds: float = 40.0) -> list[tuple[int, dict[str, Any]]]:
    """``(number, event)`` read from an open event stream until *until* is true of them."""
    got: list[tuple[int, dict[str, Any]]] = []
    buf, end = b"", time.monotonic() + seconds
    sock.settimeout(seconds)
    while not until(got):
        assert time.monotonic() < end, f"the stream gave only {got[-5:]}"
        chunk = sock.recv(65536)
        assert chunk, "the stream ended"
        buf += chunk
        *done, buf = buf.split(b"\n\n")
        for frame in done:
            lines = dict(line.split(b": ", 1) for line in frame.split(b"\n") if b": " in line)
            if b"id" in lines and b"data" in lines:
                got.append((int(lines[b"id"]), json.loads(lines[b"data"])))
    return got
