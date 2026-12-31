"""A private Chrome, bridge, web site and fake model for the browser tests.

Nothing here touches the installed Chrome, the user's profile, the real keychain or a real provider: the browser is
Chrome for Testing with a temporary profile, the bridge runs in the test process on a random port, and the pages come
from a small local site that is reachable as two origins (``127.0.0.1`` and ``localhost``).
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
EXTENSION = HERE.parent.parent / "src" / "axon" / "browser_extension"
EXTENSION_ID = "occligmlneadmfiocbnbjjhalikkfemb"
TOKEN = "e2e-token-0123456789"

try:      # the account's real home: tests may run with HOME pointed at a temp folder, where no browser is installed
    import pwd
    REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
except (ImportError, KeyError):
    REAL_HOME = Path(os.path.expanduser("~"))


def find_chrome() -> str | None:
    """Chrome for Testing: $AXON_TEST_CHROME, else the newest one Playwright downloaded. Never the installed Chrome."""
    own = os.environ.get("AXON_TEST_CHROME", "")
    if own:
        return own if Path(own).is_file() else None
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""), REAL_HOME / "Library/Caches/ms-playwright",
             REAL_HOME / ".cache/ms-playwright", REAL_HOME / "AppData/Local/ms-playwright"]
    names = ("chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
             "chrome-linux*/chrome", "chrome-win*/chrome.exe")
    found: list[tuple[int, str]] = []
    for root in filter(None, map(str, roots)):
        for name in names:
            for hit in glob.glob(f"{root}/chromium-*/{name}"):
                m = re.search(r"chromium-(\d+)", hit)
                found.append((int(m.group(1)) if m else 0, hit))
    return max(found)[1] if found else None


def why_not() -> str:
    """Why these tests cannot run here ('' when they can)."""
    if os.environ.get("AXON_BROWSER_E2E") == "0":
        return "browser tests are switched off (AXON_BROWSER_E2E=0)"
    node = shutil.which("node")
    if not node:
        return "node is not installed"
    try:
        v = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
        major = int(v.lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "node does not run"
    if major < 22:
        return f"node 22 or newer is needed for its built-in WebSocket (found {v})"
    if not find_chrome():
        return "Chrome for Testing is not installed (npx playwright install chromium, or set AXON_TEST_CHROME)"
    return ""


class CDPError(AssertionError):
    pass


class Chrome:
    """One browser for the whole test session, driven through driver.mjs."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.proc = subprocess.Popen(["node", str(HERE / "driver.mjs"), str(find_chrome()), str(EXTENSION), str(tmp)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8")
        first = json.loads(self.proc.stdout.readline() or '{"fatal": "the browser driver ended"}')    # type: ignore[union-attr]
        if "fatal" in first:
            raise CDPError(first["fatal"])
        self.product = first["product"]
        self._n = 0
        self._wait: dict[int, Future[Any]] = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()
        wait_for(lambda: any("welcome.html" in t["url"] for t in self.targets()), 60, "the page that opens after installing")

    def _read(self) -> None:
        for line in self.proc.stdout:                  # type: ignore[union-attr]
            d = json.loads(line)
            f = self._wait.pop(d.get("id"), None)
            if f is None:
                continue
            if "error" in d:
                f.set_exception(CDPError(d["error"]))
            else:
                f.set_result(d["result"])
        for f in list(self._wait.values()):
            if not f.done():
                f.set_exception(CDPError("the browser is gone"))

    def cdp(self, method: str, params: dict[str, Any] | None = None, session: str | None = None, timeout: float = 60) -> Any:
        f: Future[Any] = Future()
        with self._lock:
            self._n += 1
            self._wait[self._n] = f
            self.proc.stdin.write(json.dumps({"id": self._n, "method": method, "params": params or {}, "session": session}) + "\n")  # type: ignore[union-attr]
            self.proc.stdin.flush()                    # type: ignore[union-attr]
        return f.result(timeout)

    def targets(self) -> list[dict[str, Any]]:
        return self.cdp("Target.getTargets")["targetInfos"]

    def attach(self, target_id: str) -> str:
        return self.cdp("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]

    def eval(self, session: str, expression: str, gesture: bool = False, timeout: float = 60) -> Any:
        r = self.cdp("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True,
                                          "userGesture": gesture}, session, timeout)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise CDPError((d.get("exception") or {}).get("description") or d.get("text"))
        return r["result"].get("value")

    def close(self) -> None:
        try:
            self.proc.stdin.close()                    # type: ignore[union-attr]
            self.proc.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


def wait_for(check: Callable[[], Any], timeout: float = 20, what: str = "") -> Any:
    end = time.time() + timeout
    while True:
        got = check()
        if got:
            return got
        if time.time() > end:
            raise AssertionError(f"timed out waiting for {what or 'the condition'} (last value: {got!r})")
        time.sleep(0.05)


# ─── the web site ─────────────────────────────────────────────────────────

SHOP = """<!doctype html><title>Shop</title>
<form action="/submitted"><input id=q name=q aria-label=Name><button id=go>Submit order</button></form>
<button id=del type=button onclick="fetch('/deleted')">Delete account</button>
<button id=ok type=button onclick="fetch('/clicked')">Show more</button>
<input id=a aria-label=A><input id=b aria-label=B><input id=c aria-label=C>
<input id=dd aria-label=D><input id=ee aria-label=E><input id=ff aria-label=F>
%s"""
FRAME = '<iframe src="http://localhost:{port}/inner" width=300 height=80></iframe>'
INNER = ("<!doctype html><title>Inner</title><input id=x aria-label=InnerField>"
         "<button id=ib type=button onclick=\"fetch('/inner-clicked')\">Inner button</button>inner secret 4242")


class Site:
    """Local pages; every requested path is recorded in :attr:`hits`."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        self.pages: dict[str, str] = {}
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?")[0]
                if path != "/favicon.ico":
                    site.hits.append(self.path)
                body = site.pages.get(path, "ok").replace("{port}", str(site.port)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.port = self.http.server_address[1]
        self.pages.update({"/": SHOP % "", "/framed": SHOP % FRAME, "/inner": INNER})
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def origin(self, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}"

    def count(self, path: str) -> int:
        return sum(1 for h in self.hits if h.split("?")[0] == path)

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()


# ─── one test's world ─────────────────────────────────────────────────────

class Call:
    """A bridge call running in the background, the way a tool call does."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.ok: Any = None
        self.err = ""
        self.seconds = 0.0
        t0 = time.time()

        def run() -> None:
            try:
                self.ok = fn()
            except Exception as e:  # noqa: BLE001 - the test looks at the text
                self.err = str(e)
            self.seconds = time.time() - t0

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def done(self, timeout: float = 30) -> "Call":
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "the call is still running"
        return self


class Panel:
    """Axon's side panel page for one tab."""

    def __init__(self, world: "World", tab: int, target: str) -> None:
        self.world, self.tab, self.target = world, tab, target
        self.id = f"tab{tab}"
        self.session = world.chrome.attach(target)

    def eval(self, js: str, gesture: bool = False) -> Any:
        return self.world.chrome.eval(self.session, js, gesture)

    def cards(self) -> list[str]:
        return self.eval("[...document.querySelectorAll('.confirm')].map((c) => c.innerText)")

    def wait_card(self, timeout: float = 20) -> str:
        return wait_for(self.cards, timeout, "a card in the panel")[0]

    def press(self, label: str) -> None:
        """Click a button of the first card by its text."""
        ok = self.eval("(() => { const b = [...document.querySelectorAll('.confirm button')].find((x) => x.textContent.trim() === "
                       + json.dumps(label) + "); if (b) b.click(); return !!b; })()")
        assert ok, f"no button {label!r} on the card: {self.cards()}"

    def steps(self) -> str:
        return self.eval("document.getElementById('messages').innerText")

    def send(self, prompt: str) -> None:
        self.eval(f"document.getElementById('prompt').value = {json.dumps(prompt)}; document.getElementById('send').click(); 1")

    def close(self) -> None:
        self.world.chrome.cdp("Target.closeTarget", {"targetId": self.target})


class World:
    """Chrome with the extension, connected to a bridge of its own."""

    def __init__(self, chrome: Chrome, bb: Any, server: Any, site: Site, model: Any) -> None:
        self.chrome, self.bb, self.server, self.site, self.model = chrome, bb, server, site, model
        self.sw = self._worker()

    @property
    def bridge(self) -> Any:
        return self.bb.get_bridge()

    def _worker(self) -> str:
        def find() -> Any:
            return next((t for t in self.chrome.targets() if t["type"] == "service_worker" and EXTENSION_ID in t["url"]), None)
        if not find():       # asleep: any tab event wakes it
            self.chrome.cdp("Target.createTarget", {"url": "about:blank"})
        session = self.chrome.attach(wait_for(find, 60, "the extension's service worker")["targetId"])

        def started() -> Any:                            # the worker is listed before its script has run
            try:
                return self.chrome.eval(session, "typeof enablePanel === 'function' && !!chrome.storage")
            except CDPError:
                return False
        wait_for(started, 60, "the extension's service worker to start")
        return session

    def ext(self, js: str) -> Any:
        """Run code in the extension's service worker."""
        return self.chrome.eval(self.sw, js)

    def reset(self) -> None:
        """A clean extension that knows only this test's bridge. Must run before any panel opens, so that no panel ever
        looks for the user's own bridge on the default port."""
        keep = self.chrome.cdp("Target.createTarget", {"url": "about:blank"})["targetId"]
        for t in self.chrome.targets():
            if t["type"] == "page" and t["targetId"] != keep:
                try:
                    self.chrome.cdp("Target.closeTarget", {"targetId": t["targetId"]})
                except CDPError as e:
                    if "No target" not in str(e):        # a side panel closes together with its tab
                        raise
        self.ext("STALL_MS = 20000; if (globalThis.realRunIn) runIn = globalThis.realRunIn; 1")     # what a test changed
        self.ext("Promise.all([chrome.storage.local.clear(), chrome.storage.session.clear()]).then(() => chrome.storage.local.set("
                 + json.dumps({"serverUrl": self.server.url, "token": self.server.token, "showShots": False}) + ")).then(() => 1)")

    def allow(self, level: str = "full", *hosts: str) -> None:
        """Save a site level for the test origins, as the user would have done before."""
        levels = {self.site.origin(h): level for h in (hosts or ("127.0.0.1", "localhost"))}
        self.ext("chrome.storage.local.get('siteLevels').then((v) => chrome.storage.local.set({siteLevels: {...(v.siteLevels || {}), ..."
                 + json.dumps(levels) + "}})).then(() => 1)")

    def tab(self, path: str = "/", host: str = "127.0.0.1", active: bool = True) -> int:
        url = self.site.origin(host) + path
        tab = self.ext(f"chrome.tabs.create({{url: {json.dumps(url)}, active: {json.dumps(active)}}}).then((t) => t.id)")
        wait_for(lambda: self.ext(f"chrome.tabs.get({tab}).then((t) => t.status === 'complete' && t.url === {json.dumps(url)})"), 30, url)
        return tab

    def page(self, tab: int) -> str:
        """DevTools session of the web page in a tab."""
        url = self.ext(f"chrome.tabs.get({tab}).then((t) => t.url)")
        return self.chrome.attach(next(t for t in self.chrome.targets() if t["type"] == "page" and t["url"] == url)["targetId"])

    def panel(self, tab: int, connected: bool = True) -> Panel:
        url = f"chrome-extension://{EXTENSION_ID}/sidepanel.html?tab={tab}"
        target = self.chrome.cdp("Target.createTarget", {"url": url, "background": True})["targetId"]
        p = Panel(self, tab, target)
        if connected:
            wait_for(lambda: self.bridge.panel_connected(p.id), 30, "the panel to connect")
        return p

    def call(self, action: str, params: dict[str, Any] | None = None, panel: Panel | None = None, **kw: Any) -> Call:
        kw.setdefault("timeout", 20)
        kw.setdefault("limit", 300_000)
        return Call(lambda: self.bridge.call(action, params or {}, owner=panel.id if panel else None, **kw))

    def read(self, panel: Panel) -> str:
        c = self.call("read", {"mode": "fields"}, panel).done()
        assert c.ok, c.err
        return c.ok

    def refs(self, panel: Panel) -> Callable[[str], str]:
        """Read the page; the returned function gives the ref of the field or button with that exact label."""
        rows = [[x.strip() for x in line.split("|")] for line in self.read(panel).splitlines() if " | " in line]

        def ref(label: str) -> str:
            return next(r[0] for r in rows if r[2] == label)
        return ref
