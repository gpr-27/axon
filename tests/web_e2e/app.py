"""A real ``axon dash`` process against the fake model, with a temporary home and a temporary git workspace."""
from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from cdp import Browser, Page  # noqa: E402
from fake_llm import FakeLLMServer, Recorded, script_from_rules  # noqa: E402
from harness import create_axon_env  # noqa: E402

COOKIE = "axon_dash"


class Gate:
    """A pause in a scripted answer that ends when the test says so: ``{"delay": gate}``."""

    def __init__(self) -> None:
        self.reached, self._go = threading.Event(), threading.Event()

    def __float__(self) -> float:
        self.reached.set()
        self._go.wait(120)
        return 0.0

    def open(self) -> None:
        self._go.set()


def rules(req: Recorded) -> Any:
    """What the fake model answers, by a word in the last message. ``k`` counts the tool results since then."""
    u, k = req.last_user_text(), 0
    for m in reversed(req.messages):
        if m.get("role") == "tool":
            k += 1
        elif m.get("role") == "user":
            break
    if "TOUCH" in u:             # needs a permission, then a second one
        if k < 2:
            return [{"tool": "Bash", "args": {"command": f"touch made{k + 1}.txt", "description": "Create a file"}}]
        return [{"text": "Both files are there."}]
    if "ASK" in u and not k:
        return [{"tool": "AskUserQuestion", "args": {"questions": [{"question": "Which database?", "header": "Database", "multiSelect": False,
                 "options": [{"label": "Postgres", "description": "In the stack"}, {"label": "SQLite", "description": "No server"}]}]}}]
    if "PLAN" in u and not k:
        return [{"tool": "ExitPlanMode", "args": {"plan": "1. Do it"}}]
    if "PICK" in u and not k:    # the tool of ask_server.py, which asks the person something
        return [{"tool": "mcp__tracker__pick", "args": {}}]
    return [{"text": "OK, noted."}]


class App:
    def __init__(self, root: Path) -> None:
        self.llm = FakeLLMServer(("gpt-4o",)).start()
        self.llm.default_script = script_from_rules(rules)
        self.env = create_axon_env(root, self.llm, git=True)
        self.root, self.ws = root, self.env.workspace
        (self.ws / "app.py").write_text("def main():\n    print('hi')\n", encoding="utf-8")
        subprocess.run("git add -A && git commit -qm init", shell=True, cwd=self.ws, env=self.env.env, check=True)
        (self.env.axon_home / "mcp.json").write_text(json.dumps({"mcpServers": {"tracker": {
            "command": sys.executable, "args": [str(Path(__file__).with_name("ask_server.py"))]}}}), encoding="utf-8")
        self.env.trust(self.ws)                  # new chats start in the default mode only in a trusted folder
        self.port, self.cookie, self.key, self.link = 0, "", "", ""
        self.proc: subprocess.Popen[bytes] | None = None
        self.start()
        self.cookie = self.sign_in(self.link)

    def script(self, fn: Callable[[Recorded], Any]) -> None:
        self.llm.default_script = script_from_rules(fn)

    # ── the server ──
    def start(self) -> None:
        log = self.root / "dash.log"
        with open(log, "wb") as out:
            self.proc = subprocess.Popen([sys.executable, "-m", "axon", "dash", "--no-open", "--port", str(self.port), "--workspace", str(self.ws)],
                                         cwd=self.ws, env=self.env.env, stdout=out, stderr=subprocess.STDOUT,
                                         # tests run from a background job inherit an ignored SIGINT: stop() would end in a kill
                                         preexec_fn=None if os.name != "posix" else lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        end = time.monotonic() + 90
        while time.monotonic() < end:
            m = re.search(r"http://127\.0\.0\.1:(\d+)/\?t=\S+", log.read_text("utf-8", "replace"))
            if m:
                self.link, self.port = m.group(0), int(m.group(1))
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        raise AssertionError("axon dash did not start: " + log.read_text("utf-8", "replace")[-2000:])

    def stop(self, sig: int = signal.SIGINT) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(sig)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)

    def close(self) -> None:
        self.stop()
        self.llm.stop()

    # ── plain HTTP, as the signed-in browser ──
    def http(self, method: str, path: str, body: Any = None, port: int = 0, cookie: str | None = None) -> tuple[int, dict[str, str], bytes]:
        port = port or self.port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        head = {"Cookie": f"{COOKIE}={self.cookie if cookie is None else cookie}", "Origin": f"http://127.0.0.1:{port}",
                "X-Axon-Key": self.key}
        data = None
        if method == "POST":
            data = json.dumps(body or {})
            head["Content-Type"] = "application/json"
        try:
            conn.request(method, path, data, head)
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            conn.close()

    def api(self, path: str, body: Any = None) -> Any:
        st, _, raw = self.http("GET" if body is None else "POST", path, body)
        assert st == 200, (st, raw[:400])
        return json.loads(raw)

    def sign_in(self, link: str) -> str:
        port, path = re.match(r"http://127\.0\.0\.1:(\d+)(/.*)", link).groups()  # type: ignore[union-attr]
        st, head, raw = self.http("GET", path, port=int(port), cookie="")
        assert st == 302, (st, raw)
        self.key = head["location"].split("#k=")[1]
        return re.search(rf"{COOKIE}=([^;]+)", head["set-cookie"]).group(1)  # type: ignore[union-attr]

    # ── pages ──
    def page(self, browser: Browser, path: str = "/", port: int = 0, cookie: str = "", **kw: Any) -> Page:
        """A signed-in page, ready to type in."""
        p = browser.page(**kw)
        url = f"http://127.0.0.1:{port or self.port}"
        p.cdp("Network.setCookie", {"name": COOKIE, "value": cookie or self.cookie, "url": url, "httpOnly": True, "sameSite": "Strict"})
        p.cdp("Page.addScriptToEvaluateOnNewDocument", {"source": "try { if (!localStorage.getItem('axon-page-key')) "       # what signing in leaves here
              f"localStorage.setItem('axon-page-key', '{self.key}'); }} catch (e) {{ /* a frame without storage */ }}"})
        p.goto(url + path)
        ready(p)
        return p


BOX = "document.querySelector('.pane.on .composer textarea')"


def ready(p: Page) -> None:
    p.wait(f"!!{BOX} && document.activeElement === {BOX}", what="the message box")


def send(p: Page, text: str) -> None:
    p.js(f"{BOX}.focus()")
    p.type(text)
    if p.js("matchMedia('(pointer: coarse) and (hover: none)').matches"):                                   # there Enter is a new line
        p.js("document.querySelector('.pane.on #send-btn').click()")
    else:
        p.key("Enter")


def new_chat(app: App, browser: Browser, **kw: Any) -> tuple[str, Page]:
    sid = app.api("/api/chat/new", {})["session"]
    return sid, app.page(browser, f"/#/chat/{sid}", **kw)


def idle(app: App, sid: str, timeout: float = 60) -> dict[str, Any]:
    """Wait for the chat to finish, and return its state."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = app.api(f"/api/chat/state?session={sid}&create=0")
        if not st["busy"] and not st.get("none"):
            return st
        time.sleep(0.05)
    raise AssertionError("the turn did not finish")


def answers(p: Page) -> list[str]:
    """The text of every answer on the page, in order."""
    return p.js("[...document.querySelectorAll('.pane.on .feed .entry.a')].map(a => [...a.querySelectorAll('.md')].map(m => m.innerText.trim()).join('\\n'))")
