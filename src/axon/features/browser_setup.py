"""`axon chrome` and /chrome: set up Axon in Chrome with one command, for people who never want to look for a folder of code.

Everything a program may do is done here. Chrome keeps two steps for the person: an extension that is not from the Chrome Web
Store is added only when somebody turns on Developer mode and drops its folder on the extensions page. Once Axon in Chrome is
in the store (STORE_ID), the store page opens instead, and one click is left."""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axon import storage
from axon.features import browser_bridge as bb

STORE_ID = ""                    # the id that the Chrome Web Store gives it; empty until it is published there
WAIT_SECONDS = 900.0
PAGE = "chrome://extensions"
FOLDER = "Axon in Chrome"


@dataclass(frozen=True)
class Browser:
    """A browser that Axon's side panel works in, and what each system calls it."""
    name: str
    mac_id: str                  # bundle id
    mac_app: str
    mac_data: str                # its profiles, below ~/Library/Application Support
    commands: tuple[str, ...]    # Linux programs
    linux_data: str              # its profiles, below ~/.config
    win_id: str                  # the start of its ProgId
    win_exe: str

    @property
    def switch(self) -> str:
        return "on the left" if self.name == "Edge" else "at the top right"


BROWSERS = (
    Browser("Chrome", "com.google.chrome", "Google Chrome", "Google/Chrome", ("google-chrome", "google-chrome-stable"), "google-chrome", "ChromeHTML", "chrome.exe"),
    Browser("Edge", "com.microsoft.edgemac", "Microsoft Edge", "Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable"), "microsoft-edge", "MSEdgeHTM", "msedge.exe"),
    Browser("Brave", "com.brave.browser", "Brave Browser", "BraveSoftware/Brave-Browser", ("brave-browser", "brave"), "BraveSoftware/Brave-Browser", "BraveHTML", "brave.exe"),
    Browser("Vivaldi", "com.vivaldi.vivaldi", "Vivaldi", "Vivaldi", ("vivaldi", "vivaldi-stable"), "vivaldi", "VivaldiHTM", "vivaldi.exe"),
    Browser("Chromium", "org.chromium.chromium", "Chromium", "Chromium", ("chromium", "chromium-browser"), "chromium", "ChromiumHTM", "chromium.exe"),
)


# ─── the person's browser ─────────────────────────────────────────────────

def _registry(root: str, key: str, name: str = "") -> str:
    import winreg
    w: Any = winreg              # exists only on Windows
    try:
        with w.OpenKey(getattr(w, root), key) as k:
            return str(w.QueryValueEx(k, name)[0])
    except OSError:
        return ""


def default_browser_id() -> str:
    """What this computer calls the browser that opens links: a bundle id, a ProgId or a .desktop file. '' when unknown."""
    try:
        if sys.platform == "darwin":
            with open(Path.home() / "Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist", "rb") as f:
                rows = plistlib.load(f).get("LSHandlers", [])
            return next((str(r.get("LSHandlerRoleAll", "")) for r in rows if r.get("LSHandlerURLScheme") == "https"), "")
        if sys.platform == "win32":
            return _registry("HKEY_CURRENT_USER", r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice", "ProgId")
        return subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def program_of(b: Browser) -> str:
    """The program that starts this browser; '' when it is not installed."""
    if sys.platform == "darwin":
        return next((str(p) for d in (Path("/Applications"), Path.home() / "Applications") if (p := d / f"{b.mac_app}.app").is_dir()), "")
    if sys.platform == "win32":
        key = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{b.win_exe}"
        return _registry("HKEY_CURRENT_USER", key) or _registry("HKEY_LOCAL_MACHINE", key)
    return next((p for c in b.commands if (p := shutil.which(c))), "")


def find_browser() -> tuple[Browser, str] | None:
    """The browser the person uses when Axon can work in it, else the first one that is installed."""
    mine = default_browser_id().lower()
    there = [(b, p) for b in BROWSERS if (p := program_of(b))]
    names = {b.name: (b.mac_id, b.win_id.lower(), *b.commands) for b in BROWSERS}
    return next((x for x in there if mine.startswith(names[x[0].name])), there[0] if there else None)


# ─── what a program can do ────────────────────────────────────────────────

def folder() -> Path:
    return storage.axon_home() / "chrome" / FOLDER


def copy_extension() -> Path:
    """Put the extension where Chrome can keep loading it: an update of Axon may move the folder it comes in. The manifest is
    written last, because its version tells the running extension that all of the new one is there."""
    from axon.tools.textio import atomic_write_bytes
    src, dst = bb.extension_dir(), folder()
    files = sorted((p.relative_to(src) for p in src.rglob("*") if p.is_file() and not p.name.startswith(".")),
                   key=lambda f: (f.name == "manifest.json", str(f)))
    for f in files:
        data = (src / f).read_bytes()
        if not (dst / f).is_file() or (dst / f).read_bytes() != data:
            atomic_write_bytes(dst / f, data)
    for old in list(dst.rglob("*")):
        if old.is_file() and old.relative_to(dst) not in files:
            old.unlink(missing_ok=True)
    return dst


def refresh() -> None:
    """After an update of Axon: the folder that Chrome loads gets the new version too. Only when `axon chrome` made it."""
    try:
        if folder().is_dir():
            copy_extension()
    except OSError:
        pass                     # the panel says which version runs


def report_file() -> Path:
    return storage.state_path("browser_extension.json")


def report(version: Any) -> None:
    """The extension is there: it says so through the launcher when it is added or updated."""
    if isinstance(version, str) and 0 < len(version) <= 20 and version.replace(".", "").isdigit():
        bb._write_private(report_file(), json.dumps({"version": version, "seen": int(time.time())}))


def last_report() -> dict[str, Any]:
    try:
        got = json.loads(report_file().read_text(encoding="utf-8"))
        return got if isinstance(got, dict) and isinstance(got.get("seen"), (int, float)) else {}
    except (OSError, ValueError):
        return {}


def prepare(b: Browser) -> str:
    """Everything but the person's own steps. Returns what went wrong, or ''."""
    bb.stopped_file().unlink(missing_ok=True)
    if sys.platform == "darwin":
        (Path.home() / "Library/Application Support" / b.mac_data).mkdir(parents=True, exist_ok=True)       # not opened once yet
    elif sys.platform != "win32":
        (Path.home() / ".config" / b.linux_data).mkdir(parents=True, exist_ok=True)
    try:
        bb.install_native_host()
        if not STORE_ID:
            copy_extension()
    except OSError as e:
        return f"A file could not be written: {e}"
    if not (bb._replace_old_daemon(bb.DEFAULT_PORT) and bb.start_daemon()):
        return f"Axon did not start in the background. Why: {storage.logs_dir() / 'browser.log'}"
    return ""


def _may_open() -> bool:
    from axon.features.dashboard import has_display
    return has_display() and os.environ.get("BROWSER", "") not in ("true", "false", ":")        # "open nothing"


def _start(argv: list[str]) -> bool:
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError:
        return False


def open_all(b: Browser, program: str) -> None:
    """The page in the browser, and the window with the folder in front of it."""
    from axon.ui.clipboard import copy_to_clipboard
    page = f"https://chromewebstore.google.com/detail/{STORE_ID}" if STORE_ID else PAGE
    if sys.platform == "darwin":
        _start(["open", "-b", b.mac_id, page])
    else:                        # there a browser opens no chrome:// page for another program
        _start([program, page] if STORE_ID else [program])
    if STORE_ID:
        return
    copy_to_clipboard(str(folder()) if sys.platform == "darwin" else PAGE)
    time.sleep(1.5)              # the browser comes to the front first
    if sys.platform == "darwin":
        _start(["open", "-R", str(folder())])
    elif sys.platform == "win32":
        _start(["explorer", f"/select,{folder()}"])
    else:
        _start(["xdg-open", str(folder().parent)])


# ─── the command ──────────────────────────────────────────────────────────

def _keys() -> str:
    return "Cmd+E" if sys.platform == "darwin" else "Ctrl+E"


def steps(b: Browser) -> str:
    if STORE_ID:
        return f'One step is left: press "Add to {b.name}" on the page that opens.'
    window = {"darwin": "the Finder window", "win32": "the Explorer window"}.get(sys.platform, "the window that opens")
    if sys.platform == "darwin":
        first = f'Turn on "Developer mode", {b.switch} of the page that opens in {b.name}.'
        other = "Its path is copied: in the file window press Cmd+Shift+G, then paste."
    else:
        first = f'In {b.name}, paste {PAGE} into the address bar (it is copied) and press Enter. Turn on "Developer mode", {b.switch} of that page.'
        other = f"It is here: {folder()}"
    return (f"Two steps are left. {b.name} lets only you do them:\n"
            f"  1. {first}\n"
            f'  2. Drag the folder "{FOLDER}" from {window} onto that page.\n'
            f'     Dragging does not work? Press "Load unpacked" there and choose the folder.\n     {other}')


def setup(open_it: bool = True, wait: float = WAIT_SECONDS) -> int:
    """0 when it is ready or the steps were shown, 1 when the person has not finished them, 2 when it cannot work here."""
    from axon.ui import menus
    got = find_browser()
    if got is None:
        print("Axon in Chrome needs Chrome, Edge, Brave or Vivaldi. None of them was found on this computer.\n"
              "Install Chrome (google.com/chrome), then run this again.")
        return 2
    b, program = got
    ask, before = menus.menus_enabled(), last_report()
    if before and ask:
        print(f"{FOLDER} {before.get('version', '')} was set up before, on {time.strftime('%d %B %Y', time.localtime(before['seen']))}.\n"
              f"If you see its icon in {b.name}, you are done: press {_keys()} there.")
        if not menus.choose_value(f"Set up {FOLDER} again?", [("No, it works", False, ""), (f"Yes, it is not in {b.name}", True, "")]):
            return 0
    wrong = menus.run_with_spinner("Getting Axon ready", lambda: prepare(b)) if ask else prepare(b)
    if wrong:
        print(wrong)
        return 2
    print(f"Axon is ready on this computer.\n\n{steps(b)}\n")
    if not (open_it and _may_open()):
        if not STORE_ID:
            print(f"The folder: {folder()}")
        return 0
    if ask and not menus.choose_value(f"Open {b.name}" + ("" if STORE_ID else " and the folder") + " now?", [("Yes", True, ""), ("Not now", False, "")]):
        print("Nothing was opened. `axon chrome` shows these steps again.")
        return 1
    started = time.time()
    open_all(b, program)
    if not ask:
        return 0

    def arrived() -> bool:
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if last_report().get("seen", 0) >= int(started):
                return True
            time.sleep(0.5)
        return False
    try:
        done = menus.run_with_spinner(f"Waiting for {b.name}. Ctrl+C stops waiting.", arrived)
    except KeyboardInterrupt:
        done = False
    print(f"{FOLDER} is ready. Press {_keys()} on any page, or click the Axon icon." if done else
          f"{b.name} has not reported yet. Do the steps when you like; `axon chrome` shows them again.")
    return 0 if done else 1


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="axon chrome", description="Set up Axon in Chrome: a side panel in your browser that reads pages, clicks and fills in forms with you.")
    p.add_argument("--no-open", action="store_true", help="Only show the steps; open nothing")
    return setup(not p.parse_args(argv).no_open)


def _in_tests() -> bool:
    """Some tests run every command there is: that must not set up a real browser."""
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _command(agent: Any, arg: str) -> None:
    if _in_tests():
        print(f"Sets up {FOLDER}: `axon chrome`.")
        return
    setup("--no-open" not in arg)


CLI_SUBCOMMANDS = {"chrome": main}
try:
    from axon.features import FeatureCommand
    COMMANDS = [FeatureCommand(name="/chrome", handler=_command, category="Integrations",
                               description="Set up Axon in Chrome: a side panel that works in your browser tabs",
                               usage="/chrome [--no-open]")]
except (ImportError, AttributeError):
    COMMANDS = []
