"""A small browser driver for the dashboard tests: headless Chromium over the DevTools protocol.

It talks to the browser through ``--remote-debugging-pipe`` (two inherited file descriptors), so it needs no Node, no
npm package, no WebSocket library and no open port. The browser is the headless shell that Playwright downloads
(``npx playwright install chromium-headless-shell``), or the program named by ``AXON_TEST_BROWSER``. The browser a person
uses every day is never started: only a headless shell, or a Chromium found on PATH on Linux, with an empty profile.
"""
from __future__ import annotations

import base64
import json
import os
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

_LAUNCH = "import os,sys; os.dup2(int(sys.argv[1]),3); os.dup2(int(sys.argv[2]),4); os.execv(sys.argv[3], sys.argv[3:])"
WAIT_S = 30.0            # generous: these tests also run on busy machines


def find_browser() -> str:
    """The path of a usable browser, or ''."""
    named = os.environ.get("AXON_TEST_BROWSER", "")
    if named:
        return named if Path(named).is_file() else ""
    # the real home, not $HOME: a test may have pointed that at a temporary folder
    import pwd
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    for root in (home / "Library/Caches/ms-playwright", home / ".cache/ms-playwright"):
        hits = [p for pat in ("chromium_headless_shell-*/*/chrome-headless-shell", "chromium_headless_shell-*/*/headless_shell",
                              "chromium-*/chrome-linux*/chrome") for p in root.glob(pat) if os.access(p, os.X_OK)]
        if hits:
            return str(max(hits, key=lambda p: p.stat().st_mtime))
    if sys.platform.startswith("linux"):
        for name in ("chrome-headless-shell", "chromium", "chromium-browser"):
            if shutil.which(name):
                return str(shutil.which(name))
    return ""


def why_unavailable() -> str:
    if os.name != "posix":
        return "the browser tests drive Chromium through POSIX file descriptors"
    if not find_browser():
        return ("no test browser found: run `npx playwright install chromium-headless-shell`, "
                "or set AXON_TEST_BROWSER to a headless Chromium")
    return ""


class CDPError(RuntimeError):
    pass


class Browser:
    def __init__(self, profile: Path) -> None:
        import fcntl
        r_in, w_in = os.pipe()          # we write commands, the browser reads them on fd 3
        r_out, w_out = os.pipe()        # the browser writes replies on fd 4
        fds = tuple(fcntl.fcntl(fd, fcntl.F_DUPFD, 10) for fd in (r_in, w_out))     # high numbers: the launcher moves them to 3 and 4
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(profile), "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "LANG": "en_US.UTF-8"}
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _LAUNCH, str(fds[0]), str(fds[1]), find_browser(), "--headless", "--remote-debugging-pipe",
             f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-gpu",
             "--disable-background-networking", "--disable-component-update", "--disable-sync", "--mute-audio", "--use-mock-keychain",
             "--password-store=basic", "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
             *(["--no-sandbox"] if sys.platform.startswith("linux") else []), "about:blank"],
            pass_fds=fds, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        for fd in (r_in, w_out, *fds):
            os.close(fd)
        self._w, self._r, self._buf, self._id = w_in, r_out, b"", 0
        self._replies: dict[int, dict[str, Any]] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self.call("Browser.getVersion")

    def pump(self, timeout: float) -> bool:
        """Read what has arrived. False when nothing came within *timeout*."""
        if not select.select([self._r], [], [], max(0.0, timeout))[0]:
            return False
        chunk = os.read(self._r, 1 << 20)
        if not chunk:
            raise CDPError("the browser went away")
        *whole, self._buf = (self._buf + chunk).split(b"\0")
        for raw in whole:
            msg = json.loads(raw)
            if "id" in msg:
                self._replies[msg["id"]] = msg
            else:
                for fn in list(self._listeners):
                    fn(msg)
        return True

    def call(self, method: str, params: dict[str, Any] | None = None, session: str = "", timeout: float = WAIT_S) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        msg: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        data = json.dumps(msg).encode() + b"\0"
        while data:
            data = data[os.write(self._w, data):]
        end = time.monotonic() + timeout
        while mid not in self._replies:
            if time.monotonic() > end:
                raise CDPError(f"{method} did not answer in {timeout:.0f} s")
            self.pump(end - time.monotonic())
        rep = self._replies.pop(mid)
        if "error" in rep:
            raise CDPError(f"{method}: {rep['error'].get('message')}")
        return rep.get("result", {})

    def page(self, width: int = 1440, height: int = 900, phone: bool = False) -> "Page":
        """A new page in its own cookie jar."""
        return Page(self, width, height, phone)

    def close(self) -> None:
        try:
            self.call("Browser.close", timeout=5)
        except (CDPError, OSError):
            pass            # already gone; the wait below settles it either way
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(10)
        for fd in (self._w, self._r):
            os.close(fd)


_KEYS = {"Enter": (13, "\r"), " ": (32, " "), "Space": (32, " "), "Tab": (9, ""), "Escape": (27, ""), "ArrowDown": (40, ""), "ArrowUp": (38, "")}


class Page:
    def __init__(self, browser: Browser, width: int, height: int, phone: bool) -> None:
        self.b = browser
        self.problems: list[str] = []       # script exceptions and console errors
        self.ctx = browser.call("Target.createBrowserContext")["browserContextId"]
        self.target = browser.call("Target.createTarget", {"url": "about:blank", "browserContextId": self.ctx})["targetId"]
        self.session = browser.call("Target.attachToTarget", {"targetId": self.target, "flatten": True})["sessionId"]
        browser._listeners.append(self._event)
        for domain in ("Page", "Runtime", "Network"):
            self.cdp(f"{domain}.enable")
        self.cdp("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": phone})
        self.cdp("Emulation.setFocusEmulationEnabled", {"enabled": True})
        if phone:
            self.cdp("Emulation.setTouchEmulationEnabled", {"enabled": True})

    def _event(self, msg: dict[str, Any]) -> None:
        if msg.get("sessionId") != self.session:
            return
        p = msg.get("params", {})
        if msg["method"] == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            self.problems.append("exception: " + str((d.get("exception") or {}).get("description") or d.get("text"))[:400])
        elif msg["method"] == "Runtime.consoleAPICalled" and p.get("type") in ("error", "warning"):
            self.problems.append("console: " + " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))[:400])

    def cdp(self, method: str, params: dict[str, Any] | None = None, timeout: float = WAIT_S) -> dict[str, Any]:
        return self.b.call(method, params, self.session, timeout)

    # ── reading ──
    def js(self, expression: str) -> Any:
        """The JSON value of an expression (awaited when it is a promise)."""
        r = self.cdp("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True, "userGesture": True})
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise CDPError(str((d.get("exception") or {}).get("description") or d.get("text")) + "\nin: " + expression[:300])
        return r["result"].get("value")

    def wait(self, expression: str, timeout: float = WAIT_S, what: str = "") -> Any:
        """Poll until the expression is truthy. A page that is being replaced does not count as an error."""
        end = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < end:
            try:
                last = self.js(f"(async () => {{ const v = await ({expression}); return v instanceof Node ? true : v; }})()")
                if last:
                    return last
            except CDPError as e:
                last = str(e)
            self.pause(0.05)
        raise AssertionError(f"timed out after {timeout:.0f} s waiting for {what or expression}\nlast: {last!r}\nproblems: {self.problems}\n"
                             f"page: {self._safe_text()[-1500:]}")

    def pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self.b.pump(left)

    def _safe_text(self) -> str:
        try:
            return str(self.js("document.body ? document.body.innerText : ''"))
        except CDPError as e:
            return f"(unreadable: {e})"

    def count(self, selector: str) -> int:
        return int(self.js(f"document.querySelectorAll({json.dumps(selector)}).length"))

    def text(self, selector: str) -> str:
        return str(self.js(f"[...document.querySelectorAll({json.dumps(selector)})].map(e => e.innerText).join('\\n')"))

    # ── acting ──
    def goto(self, url: str) -> None:
        self.cdp("Page.navigate", {"url": url})

    def reload(self) -> None:
        self.js("window.__before = true")
        self.cdp("Page.reload")
        self.wait("!window.__before", what="the new page")

    def key(self, key: str, *, alt: bool = False, ctrl: bool = False, shift: bool = False, code: str = "", repeat: bool = False) -> None:
        """One real key press: the page receives keydown, the text it types and keyup, as from a keyboard."""
        vk, text = _KEYS.get(key, (ord(key.upper()) if len(key) == 1 else 0, key if len(key) == 1 else ""))
        name = " " if key == "Space" else key
        base = {"key": name, "code": code or ("Space" if name == " " else f"Key{key.upper()}" if len(key) == 1 and key.isalpha() else name),
                "windowsVirtualKeyCode": vk, "modifiers": (1 if alt else 0) | (2 if ctrl else 0) | (8 if shift else 0)}
        text = "" if alt or ctrl else text
        self.cdp("Input.dispatchKeyEvent", {**base, "type": "keyDown" if text else "rawKeyDown", "autoRepeat": repeat, **({"text": text} if text else {})})
        self.cdp("Input.dispatchKeyEvent", {**base, "type": "keyUp"})

    def type(self, text: str, delay: float = 0.0) -> None:
        for ch in text:
            self.key(ch)
            if delay:
                self.pause(delay)

    def click(self, selector: str, text: str = "") -> None:
        """A real mouse click in the middle of the last element that matches (and holds *text*)."""
        find = (f"[...document.querySelectorAll({json.dumps(selector)})].filter(e => e.getClientRects().length && e.innerText.includes({json.dumps(text)})).pop()")
        self.wait(f"!!({find})", what=f"{selector} {text!r}")
        x, y = self.js(f"(() => {{ const e = {find}; e.scrollIntoView({{ block: 'center' }}); const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; }})()")
        for kind in ("mousePressed", "mouseReleased"):
            self.cdp("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})

    def shot(self, path: Path) -> None:
        Path(path).write_bytes(base64.b64decode(self.cdp("Page.captureScreenshot")["data"]))

    def close(self) -> None:
        self.b._listeners.remove(self._event)
        try:
            self.b.call("Target.disposeBrowserContext", {"browserContextId": self.ctx})
        except CDPError:
            pass            # the browser is already closing
