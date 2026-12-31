"""
Packs Axon in Chrome for the Chrome Web Store and prints the texts that its form asks for.

The store gives the extension an id of its own, so the `key` of the manifest stays out of the package. After the first
upload put that id into STORE_ID in src/axon/features/browser_setup.py: `axon chrome` then opens the store page, and one
click is all that is left for a person. Uploading needs the owner's developer account (5 dollars, once).

Usage:
    python scripts/pack_extension.py [--out FOLDER]        (default: dist)
"""
from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "src" / "axon" / "browser_extension"
PRIVACY = "https://github.com/gpr-27/axon/blob/main/docs/chrome-privacy.md"
ABOUT = """Axon in Chrome puts Axon, the coding agent that runs on your own computer, beside the page you are looking at.

Ask it to find something on a page, fill in a form, compare your open tabs, read the errors of a page or do a task in several steps. You see every step while it happens, and Stop ends it at once.

You decide what it may do:
- for each site: ask first, read only, full control or not allowed
- it asks before purchases, sign-ups, deletions, uploads and downloads
- passwords and CAPTCHAs stay yours

Choose any provider and model you have a key for, or a local model with Ollama or LM Studio. Keys stay on your computer.

This extension needs Axon on your computer. Install it from https://github.com/gpr-27/axon, then run: axon chrome"""
PURPOSE = "A side panel in which you chat with the Axon agent on your own computer, and in which it reads and operates the pages you allow."
REASONS = {
    "<all_urls>": "The person decides on which sites Axon works, so the sites are not known before. Without a decision for a site Axon asks first.",
    "activeTab": "Reads the page in front when the person has limited the extension's access to sites in Chrome.",
    "alarms": "Starts the tasks that the person has scheduled, and looks for a new version of the extension.",
    "contextMenus": "\"Ask Axon about the selected text\" and \"Fill this form with Axon\" in the menu of the right mouse button.",
    "downloads": "Holds a download that Axon's click has started until the person allows it.",
    "nativeMessaging": "Starts Axon on this computer and connects to it, so nobody has to type a code or an address.",
    "notifications": "Says that Axon waits for an answer or has finished a long task.",
    "scripting": "Reads the page and clicks, types and scrolls in it, as the person has asked.",
    "sidePanel": "The chat is in Chrome's side panel.",
    "storage": "Keeps chats, settings and the rules for each site on this computer.",
    "tabGroups": "Puts the tabs that Axon has opened into one group, so they are easy to recognise.",
    "tabs": "Shows which tab Axon works in, and lets it open and compare tabs.",
    "unlimitedStorage": "Chats with pictures of pages can get larger than the usual 10 MB.",
    "webNavigation": "Notices that a page has loaded, and finds the frames in it.",
}
DATA = ("Website content and web history (the address and title of the pages it works on): used only to do what the person asks. "
        "Both go to Axon on the same computer; Axon sends what a task needs to the model provider the person has chosen. "
        "Nothing is sold, used for advertising or sent to the makers of Axon.")


def pack(out: Path) -> Path:
    manifest = json.loads((SOURCE / "manifest.json").read_text(encoding="utf-8"))
    manifest.pop("key", None)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"axon-in-chrome-{manifest['version']}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        for path in sorted(SOURCE.rglob("*")):
            name = path.relative_to(SOURCE).as_posix()
            if path.is_file() and not name.startswith((".", "__")) and name not in ("manifest.json", "README.md"):
                z.write(path, name)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Pack Axon in Chrome for the Chrome Web Store.")
    parser.add_argument("--out", type=Path, default=SOURCE.parents[2] / "dist")
    print(f"Package: {pack(parser.parse_args().out)}\nUpload it at https://chrome.google.com/webstore/devconsole\n")
    for title, text in (("Description", ABOUT), ("Category", "Tools"), ("Single purpose", PURPOSE), ("Privacy policy", PRIVACY),
                        ("Remote code", "No"), ("Data use", DATA)):
        print(f"{title}\n{text}\n")
    print("Reasons for the permissions")
    for name, why in REASONS.items():
        print(f"{name}: {why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
