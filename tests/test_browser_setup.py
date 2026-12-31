"""`axon chrome`: one command sets up Axon in Chrome, up to the two steps that Chrome keeps for the person."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import types
import zipfile
from pathlib import Path

import pytest

from axon.features import browser_bridge as bb
from axon.features import browser_setup as bs
from axon.ui import menus


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "axon"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(bb, "start_daemon", lambda *a, **k: True)
    monkeypatch.setattr(bb, "_replace_old_daemon", lambda port: True)
    monkeypatch.setattr(bs, "find_browser", lambda: (bs.BROWSERS[0], "chrome"))
    return tmp_path


def test_the_person_s_own_browser_is_used_when_axon_works_in_it(monkeypatch):
    there = {"Chrome", "Brave"}
    monkeypatch.setattr(bs, "program_of", lambda b: b.name if b.name in there else "")
    for mine, want in (("com.google.chrome", "Chrome"), ("com.brave.Browser", "Brave"), ("BraveHTML", "Brave"), ("google-chrome.desktop", "Chrome"),
                       ("com.apple.safari", "Chrome"), ("MSEdgeHTM", "Chrome"), ("", "Chrome")):
        monkeypatch.setattr(bs, "default_browser_id", lambda mine=mine: mine)
        assert bs.find_browser()[0].name == want, mine
    there.clear()
    assert bs.find_browser() is None


def test_the_store_package_is_complete_and_gives_a_reason_for_every_permission(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "pack_extension.py"
    spec = importlib.util.spec_from_file_location("_pack_extension", script)
    pack = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pack)
    with zipfile.ZipFile(pack.pack(tmp_path)) as z:
        names, manifest = set(z.namelist()), json.loads(z.read("manifest.json"))
        asked = {ref for n in names if n.endswith(".html") for ref in re.findall(r'(?:src|href)="([^":#]+)"', z.read(n).decode())}
    assert "key" not in manifest and "README.md" not in names                  # the store gives an id of its own
    assert asked and asked <= names and {"background.js", "sw/executor.js", "content.js", "icons/icon128.png"} <= names
    assert set(pack.REASONS) == {*manifest["permissions"], *manifest["host_permissions"]}


def test_the_folder_for_chrome_follows_the_package(home, monkeypatch):
    bs.refresh()
    assert not bs.folder().exists()                                 # nobody asked for it
    written = []
    from axon.tools import textio
    real = textio.atomic_write_bytes
    monkeypatch.setattr(textio, "atomic_write_bytes", lambda t, d: (written.append(t.name), real(t, d)))
    d = bs.copy_extension()
    want = {p.relative_to(bb.extension_dir()) for p in bb.extension_dir().rglob("*") if p.is_file() and not p.name.startswith(".")}
    assert {p.relative_to(d) for p in d.rglob("*") if p.is_file()} == want and written[-1] == "manifest.json"
    written.clear()
    (d / "panel.css").write_text("old")
    (d / "gone.js").write_text("from an earlier version")
    bs.refresh()
    assert written == ["panel.css"] and not (d / "gone.js").exists()


def test_the_extension_reports_through_the_launcher(home, monkeypatch):
    answers = []
    monkeypatch.setattr(bb, "_write_native", answers.append)
    monkeypatch.setattr(bb, "start_daemon", lambda *a, **k: pytest.fail("only a report"))
    for version, kept in (("0.11.0", "0.11.0"), ("<b>", "0.11.0"), (["1"], "0.11.0"), ("1.2", "1.2")):
        monkeypatch.setattr(bb, "_read_native", lambda version=version: {"cmd": "hello", "version": version})
        bb.native_main()
        assert answers[-1] == {"ok": True} and bs.last_report()["version"] == kept


def test_without_a_terminal_it_prepares_everything_and_shows_the_steps(home, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menus, "menus_enabled", lambda: False)
    monkeypatch.setattr(bs, "_start", lambda argv: pytest.fail("nothing may open in a test"))
    assert bs.main(["--no-open"]) == 0 and bb.browser_main(["install", "--no-open"]) == 0
    out = capsys.readouterr().out
    assert 'Turn on "Developer mode", at the top right' in out and str(bs.folder()) in out and "Traceback" not in out
    manifest = json.loads((home / "Library/Application Support/Google/Chrome/NativeMessagingHosts/ai.axon.browser.json").read_text())
    assert Path(manifest["path"]).is_file() and (bs.folder() / "manifest.json").is_file()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_it_opens_the_page_and_the_folder_and_waits_for_the_extension(home, monkeypatch, capsys, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(menus, "menus_enabled", lambda: True)
    monkeypatch.setattr(menus, "run_with_spinner", lambda label, work: work())
    monkeypatch.setattr(menus, "choose_value", lambda title, options, *a, **k: options[0][1])
    monkeypatch.setattr(bs, "_may_open", lambda: True)
    monkeypatch.setattr(bs.time, "sleep", lambda s: None)
    from axon.ui import clipboard
    copied, opened = [], []
    monkeypatch.setattr(clipboard, "copy_to_clipboard", lambda t: copied.append(t) or True)
    monkeypatch.setattr(bs, "_start", lambda argv: opened.append(argv) or True)
    assert bs.setup(wait=0.01) == 1 and "has not reported yet" in capsys.readouterr().out       # nobody did the steps
    if platform == "darwin":
        assert opened == [["open", "-b", "com.google.chrome", "chrome://extensions"], ["open", "-R", str(bs.folder())]] and copied == [str(bs.folder())]
    else:                                                           # Chrome opens no such page for another program there
        assert opened == [["chrome"], ["xdg-open", str(bs.folder().parent)]] and copied == ["chrome://extensions"]
    monkeypatch.setattr(bs, "_start", lambda argv: bs.report("0.11.0") or True)
    assert bs.setup(wait=5) == 0 and "is ready. Press" in capsys.readouterr().out
    monkeypatch.setattr(bs, "_start", lambda argv: pytest.fail("it is there already"))
    assert bs.setup() == 0 and "was set up before" in capsys.readouterr().out


def test_once_it_is_in_the_store_one_click_is_left(home, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(bs, "STORE_ID", "a" * 32)
    monkeypatch.setattr(menus, "menus_enabled", lambda: False)
    monkeypatch.setattr(bs, "_may_open", lambda: True)
    opened = []
    monkeypatch.setattr(bs, "_start", lambda argv: opened.append(argv) or True)
    assert bs.setup() == 0 and 'press "Add to Chrome"' in capsys.readouterr().out
    assert opened == [["open", "-b", "com.google.chrome", "https://chromewebstore.google.com/detail/" + "a" * 32]]
    assert not bs.folder().exists() and bb.extension_ids()[:2] == [bb.EXTENSION_ID, "a" * 32]


def test_no_browser_and_no_background_axon_are_said_in_plain_words(home, monkeypatch, capsys):
    monkeypatch.setattr(menus, "menus_enabled", lambda: False)
    monkeypatch.setattr(bb, "start_daemon", lambda *a, **k: False)
    assert bs.main([]) == 2 and "did not start in the background" in capsys.readouterr().out
    monkeypatch.setattr(bs, "find_browser", lambda: None)
    assert bs.main([]) == 2 and "Install Chrome" in capsys.readouterr().out


def test_windows_gets_a_launcher_in_the_registry(home, monkeypatch):
    keys = {}

    class Key:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None
    fake = types.SimpleNamespace(HKEY_CURRENT_USER="HKCU", REG_SZ=1, CreateKey=lambda root, name: Key(name),
                                 SetValueEx=lambda key, name, zero, kind, value: keys.__setitem__(key.name, value))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    assert not bb.native_host_installed()
    manifest = bb.install_native_host()[0]
    assert bb.native_host_installed() and keys[r"Software\Google\Chrome\NativeMessagingHosts\ai.axon.browser"] == str(manifest)
    launcher = Path(json.loads(manifest.read_text())["path"])
    assert launcher.suffix == ".bat" and b"-m axon browser native\r\n" in launcher.read_bytes()
