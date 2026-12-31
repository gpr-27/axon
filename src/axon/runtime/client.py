"""A client of the daemon, and the terminal that attaches to it (``axon --daemon``).

The terminal shows the daemon's events and sends what is typed; the turn runs in the daemon, so closing the terminal does
not stop it. It is a plain line terminal: for menus, diffs and the full screen view use ``axon`` without ``--daemon``."""
from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote


class DaemonError(Exception):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class Client:
    def __init__(self, port: int, version: str = "", same_passphrase: bool = True) -> None:
        self.port, self.version, self.same_passphrase = port, version, same_passphrase

    def _open(self, timeout: float) -> http.client.HTTPConnection:
        """A new connection whose server has just proved itself on it. The port of a daemon that is gone may belong to
        anybody, so cookie and page key go over this connection or none."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        if _hello(conn, self.port) is None:
            conn.close()
            raise DaemonError("The daemon does not answer.")
        conn.auto_open = 0                        # never reconnect without the proof
        return conn

    def _headers(self) -> dict[str, str]:
        """This computer's own page, as far as the server is concerned: made from the sign-in key in AXON_HOME."""
        from axon.features.dashboard import COOKIE_NAME, KEY_HEADER, SignIns
        s = SignIns()
        return {"Cookie": f"{COOKIE_NAME}={s.cookie()}", KEY_HEADER: s.page_key(), "Origin": f"http://127.0.0.1:{self.port}",
                "Content-Type": "application/json"}

    def request(self, method: str, path: str, body: Any = None, timeout: float = 60.0) -> dict[str, Any]:
        conn = self._open(timeout)
        try:
            conn.request(method, path, None if body is None else json.dumps(body).encode(), self._headers())
            r = conn.getresponse()
            data = json.loads(r.read() or b"{}")
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise DaemonError(f"The daemon does not answer ({type(e).__name__}).") from None
        finally:
            conn.close()
        if r.status >= 400:
            raise DaemonError(str(data.get("error") or f"request failed ({r.status})"), r.status)
        return data

    def get(self, path: str) -> dict[str, Any]:
        return self.request("GET", path)

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", path, body)

    def stream(self, session: str, since: int, epoch: str) -> Iterator[tuple[str, int, dict[str, Any]]]:
        """``("event", number, data)`` for each event after *since*, ``("gap", 0, {})`` when they cannot be given any more.
        Ends when the connection does."""
        conn = self._open(30)                                                   # the server sends a keepalive every 10 s
        try:
            conn.request("GET", f"/api/events?session={quote(session)}&since={since}&epoch={quote(epoch)}", headers=self._headers())
            r = conn.getresponse()
            if r.status != 200:
                raise DaemonError("this chat is not open in the daemon", r.status)
            name, number = "", 0
            while line := r.readline():
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if text.startswith("event: "):
                    name = text[7:]
                elif text.startswith("id: "):
                    number = int(text[4:])
                elif text.startswith("data: "):
                    yield ("gap", 0, {}) if name == "gap" else ("event", number, json.loads(text[6:]))
                    name = ""
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise DaemonError(f"The connection to the daemon ended ({type(e).__name__}).") from None
        finally:
            conn.close()


def _hello(conn: http.client.HTTPConnection, port: int) -> dict[str, Any] | None:
    """What the server on *conn* says about itself, if it proves that it is a daemon of this AXON_HOME."""
    from axon.features.dashboard import SignIns
    from axon.runtime import daemon
    nonce = secrets.token_hex(16)
    try:
        conn.request("GET", f"/daemon/hello?nonce={nonce}")
        hello = json.loads(conn.getresponse().read())
        said = str(hello.get("proof") or "")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return None
    key = SignIns().key()
    if said != daemon.proof(key, nonce, port):
        return None
    # without a passphrase here, nothing that this client expects to be encrypted is at stake
    mine = daemon.seal_mark(key, nonce)
    hello["same_passphrase"] = not mine or hello.get("seal") == mine
    return hello


def connect() -> Client | None:
    """The running daemon, once it has proved that it is one of this AXON_HOME. Nothing secret is sent before that."""
    from axon.runtime import daemon
    try:
        port = int(json.loads(daemon.info_file().read_text(encoding="utf-8"))["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        hello = _hello(conn, port)
    finally:
        conn.close()
    if hello is None:
        return None
    return Client(port, str(hello.get("version") or ""), hello["same_passphrase"])


# ─── the attached terminal ───

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")      # a model or a tool must not steer the terminal
_TEAL, _GRAY, _OFF = "\033[36m", "\033[90m", "\033[0m"


def clean(text: Any) -> str:
    return _CONTROL.sub("", str(text))


class Terminal:
    def __init__(self, client: Client, out: Any = None, color: bool | None = None) -> None:
        self.client, self.out = client, out or sys.stdout
        self.color = self.out.isatty() and not os.environ.get("NO_COLOR") if color is None else color
        self.session = self.epoch = self.workspace = ""
        self.since = 0
        self.asks: dict[str, dict[str, Any]] = {}        # what waits for an answer, oldest first
        self.busy = False
        self.idle = threading.Event()
        self.closed = False
        self.failed = False
        self._mid = False                                  # in the middle of a line of answer text

    def say(self, text: str, tone: str = "") -> None:
        if self._mid:
            self.out.write("\n")
            self._mid = False
        self.out.write((f"{tone}{text}{_OFF}" if tone and self.color else text) + "\n")
        self.out.flush()

    def open(self, workspace: str, resume: str = "") -> None:
        state = self.client.post("/daemon/chat", {"workspace": workspace, "resume": resume})
        self.workspace = workspace
        self.use(state)

    def use(self, state: dict[str, Any]) -> None:
        """Show the chat of *state* from where it is: the end of its record, then the live events after that."""
        self.session, self.epoch, self.since = state["session"], state["epoch"], state["seq"]
        try:
            page = self.client.get(f"/api/session/{quote(self.session)}/events?tail=1&limit=200")
            for rec in page["events"]:
                if rec["type"] in ("user", "text_delta", "tool_use", "error", "interrupted"):
                    self.show({**rec["data"], "type": rec["type"]})
            self.since, self.epoch = page["seq"], page["epoch"] or self.epoch
        except DaemonError:
            pass                                          # a new chat has no record yet
        self.busy = bool(state.get("busy"))
        self.asks = {}
        for ask in state.get("asks", []):
            self.show(ask)
        for m in state.get("unsent", []):
            self.say(f"Not sent (Axon stopped before it ran): {clean(m['text'])[:200]}  (/send to send it)", _GRAY)
        if not self.busy:
            self.idle.set()

    def show(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type", "")
        if kind == "text_delta":
            self.out.write(clean(ev.get("text", "")))
            self.out.flush()
            self._mid = not str(ev.get("text", "")).endswith("\n")
        elif kind == "user":
            self.say(f"› {clean(ev.get('text', ''))}", _TEAL)
        elif kind == "turn_start":
            self.busy = True
            self.idle.clear()
        elif kind == "tool_use":
            self.say(f"  → {clean(ev.get('name'))} {clean(json.dumps(ev.get('input'), ensure_ascii=False, default=str))[:160]}", _GRAY)
        elif kind == "tool_result":
            lines = clean(ev.get("content", "")).strip().splitlines()
            first = lines[0][:160] if lines else ""
            more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
            self.say(f"    {'failed: ' if ev.get('is_error') else ''}{first}{more}", _GRAY)
        elif kind == "approval_request":
            self.asks[ev["id"]] = ev
            asked = "\n".join(f"  {k + ': ' if k else ''}{v}" for k, v in ev.get("rows") or [["", ev.get("input", "")]])
            self.say(f"Allow {clean(ev.get('name') or ev.get('tool'))}? {clean(ev.get('reason', ''))}\n{clean(asked)[:4000]}\n"
                     "  1 once   2 always this session   3 always (saved rule)   n deny", _TEAL)
        elif kind == "question_request":
            self.asks[ev["id"]] = ev
            rows = "\n".join(f"  {i} {clean(o.get('label'))}  {clean(o.get('description', ''))}" for i, o in enumerate(ev.get("options", []), 1))
            self.say(f"{clean(ev.get('question'))}\n{rows}\n  number{'s' if ev.get('multi') else ''}, your own answer, or n to skip", _TEAL)
        elif kind == "elicit_request":
            self.asks[ev["id"]] = ev
            self.say("A connector asks for input. Fill it in on the page (axon dash --daemon), or type n to decline.", _TEAL)
        elif kind.endswith("_resolved"):
            if self.asks.pop(ev.get("id"), None):
                self.say(f"  answered by {clean(ev.get('by', ''))}", _GRAY)
        elif kind in ("error", "note", "interrupted"):
            self.failed = self.failed or kind == "error"
            self.say(f"  {clean(ev.get('message', ''))}", _GRAY)
        elif kind == "queued":
            self.say(f"  queued: {clean(ev.get('text', ''))[:200]}", _GRAY)
        elif kind == "turn_end":
            self.failed = bool(ev.get("is_error"))
            if ev.get("is_error"):
                self.say(f"  {clean(ev.get('error') or ev.get('stop_reason'))}", _GRAY)
        elif kind == "idle":
            self.say("")
            if not ev.get("queue"):
                self.busy = False
                self.idle.set()

    def follow(self) -> None:
        """Show events until closed. A lost connection goes on from the last number seen."""
        lost = 0.0
        while not self.closed:
            session = self.session
            try:
                for what, number, ev in self.client.stream(session, self.since, self.epoch):
                    lost = 0.0
                    if self.closed or session != self.session:
                        break
                    if what == "gap":
                        self.say("  Some output was missed; showing where the chat is now.", _GRAY)
                        self.use(self.client.get(f"/api/chat/state?session={quote(session)}"))
                        break
                    self.since = number
                    self.show(ev)
                    if ev.get("type") == "session_changed" and ev.get("session"):
                        self.use(self.client.get(f"/api/chat/state?session={quote(str(ev['session']))}"))
                        break
            except DaemonError as e:
                if self.closed:
                    return
                lost = lost or time.monotonic()
                if time.monotonic() - lost > 30:
                    self.say(f"{e} Start it again with: axon --daemon -c")
                    self.failed, self.closed = True, True
                    self.idle.set()
                    return
                time.sleep(1.0)
                fresh = connect()
                if fresh is not None and not fresh.same_passphrase:
                    self.say("The daemon was restarted with another AXON_SESSION_PASSPHRASE. Nothing more is sent to it.")
                    self.failed, self.closed = True, True
                    self.idle.set()
                    return
                if fresh is not None:                      # the daemon restarted: open the chat again there
                    self.client = fresh
                    if e.status == 404:                    # it is a new daemon, or it let this chat go: open it again
                        try:
                            self.open(self.workspace, session)
                        except DaemonError:
                            pass
            else:
                time.sleep(0.5)                            # the server ended the stream; do not spin

    def answer(self, line: str) -> None:
        aid, ask = next(iter(self.asks.items()))
        kind, word = ask["type"], line.strip()
        body: dict[str, Any] = {"session": self.session, "id": aid}
        if kind == "approval_request":
            choice = {"1": "once", "y": "once", "2": "always", "3": "rule", "n": "deny"}.get(word.lower())
            if choice is None:
                self.say("Type 1, 2, 3 or n.")
                return
            self.client.post("/api/chat/approval", {**body, "choice": choice, "args_hash": ask.get("args_hash")})
        elif kind == "question_request":
            options = [str(o.get("label")) for o in ask.get("options", [])]
            picks = [p for p in re.split(r"[,\s]+", word) if p]
            labels = None if word.lower() == "n" else (
                [options[int(p) - 1] for p in picks] if picks and all(p.isdigit() and 0 < int(p) <= len(options) for p in picks) else [word])
            self.client.post("/api/chat/answer", {**body, "labels": labels})
        elif word.lower() == "n":
            self.client.post("/api/chat/elicit", {**body, "action": "decline", "content": None})

    def send(self, line: str, waiting: str = "") -> None:
        """Send a message or command. The same ``client_id`` on the retry, so it never runs twice."""
        body = {"session": self.session, "text": line, "client_id": secrets.token_hex(12), **({"input": waiting} if waiting else {})}
        self.idle.clear()
        try:
            res = self.client.post("/api/chat/send", body)
        except DaemonError as e:
            if e.status:
                self.idle.set()
                raise
            res = self.client.post("/api/chat/send", body)
        if res.get("command"):
            text = re.sub(r"<[^>]+>", "", str(res.get("html") or ""))
            import html
            self.say(clean(html.unescape(text) or res.get("message") or ("done" if res.get("done") else "running")))
            state = res.get("state") or {}
            if state.get("session") and state["session"] != self.session:
                self.use(state)
            elif not state.get("busy"):
                self.idle.set()

    def line(self, line: str) -> bool:
        """What the person typed. False: leave."""
        word = line.strip()
        if word in ("/exit", "/quit", "/detach"):
            return False
        try:
            if self.asks and word and not word.startswith("/"):
                self.answer(word)
            elif word == "/stop":
                self.client.post("/api/chat/stop", {"session": self.session})
            elif word == "/send":
                for m in self.client.get(f"/api/chat/state?session={quote(self.session)}").get("unsent", []):
                    self.send(m["text"], waiting=m["input"])
            elif word:
                self.send(line)
        except DaemonError as e:
            self.say(str(e))
        return True


def attach(*, workspace: Path, resume: str = "", prompt: str = "", headless: bool = False) -> int:
    from axon.runtime import daemon
    try:
        term = Terminal(daemon.start(workspace=workspace))
        term.open(str(workspace), resume)
        threading.Thread(target=term.follow, daemon=True, name="axon-attach").start()
        if not headless:
            term.say(f"Attached to the Axon daemon. Chat {term.session} keeps running if you leave.\n"
                     "/stop stops the turn (or Ctrl+C), /exit or Ctrl+D leaves.", _GRAY)
        if prompt:
            term.send(prompt)
        if headless:
            term.idle.wait()
            term.closed = True
            return 1 if term.failed else 0
    except DaemonError as e:
        sys.stderr.write(f"axon: {e}\n")
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("\nLeft. The turn goes on in the daemon.\n")
        return 130
    while not term.closed:
        try:
            if not term.line(input()):
                break
        except KeyboardInterrupt:
            if not term.busy:
                break
            term.line("/stop")
        except EOFError:
            break
    term.closed = True
    print(f"\nLeft the chat. It stays in the daemon: axon --daemon -r {term.session}")
    return 0
