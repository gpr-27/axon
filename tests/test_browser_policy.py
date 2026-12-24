"""The server asks about risky browser actions itself (BR-6, BR-11), whatever the extension does."""
from __future__ import annotations

import re

import pytest

from axon import untrusted
from axon.config import Settings
from axon.errors import ToolError
from axon.features import browser_bridge as bb
from axon.features import browser_policy
from axon.permissions.engine import PermissionEngine

PAGE = """URL: http://shop.test/
e1_a | button | Delete account | button | optional | - | - | enabled
e2_a | button | Show more | button | optional | - | - | enabled
e3_a | input | Send to | text | optional | - | - | enabled
"""


class _Agent:
    def __init__(self, engine):
        self.permissions = engine


def _engine(tmp_path, mode="bypass"):
    engine = PermissionEngine(Settings(workspace=tmp_path, mode=mode))
    untrusted.mark(_Agent(engine), "BrowserRead", {}, PAGE)
    return engine


def test_a_risky_press_asks_even_in_bypass_mode(tmp_path):
    engine = _engine(tmp_path)
    for tool, args in ((bb.BrowserClickTool(), {"ref": "e1_a"}), (bb.BrowserActTool(), {"action": "key", "key": " ", "ref": "e1_a"})):
        d = engine.check(tool, args)
        assert d.outcome == "ask" and d.hard and "Delete account" in d.reason
    assert engine.check(bb.BrowserClickTool(), {"ref": "e2_a"}).outcome == "allow"
    assert engine.check(bb.BrowserClickTool(), {"ref": "e3_a"}).outcome == "allow"      # a field is not a press


def test_a_risky_press_by_its_words_asks_too(tmp_path):
    engine = _engine(tmp_path)
    for text in ("delete account", "Account", "Buy now"):                  # named, part of a risky name on the page, risky by itself
        d = engine.check(bb.BrowserClickTool(), {"text": text})
        assert d.outcome == "ask" and d.hard, text
    assert engine.check(bb.BrowserClickTool(), {"text": "Show more"}).outcome == "allow"


def test_rows_of_what_an_action_changed_count_too():
    out = bb.seal("What changed on the page:\n" + bb._FROM + '+ e4 | button | Delete all | button\ne5 button "Pay now" label: Next \u2192 Pay now\n+ f1.e6 | link | Send' + bb._TO)
    assert browser_policy.risky_rows(out) == {"e4": "Delete all", "e5": "Pay now", "f1.e6": "Send"}


def test_the_words_are_those_of_the_page_engine():
    js = (bb.extension_dir() / "content.js").read_text(encoding="utf-8")
    for name, pattern in (("RISKY", browser_policy.RISKY), ("RISKY2", browser_policy.RISKY2)):
        found = re.search(rf"^  const {name} = /(.*)/i;$", js, re.M)
        assert found and found.group(1) == pattern.pattern, name


def test_after_a_page_was_read_data_does_not_leave_in_an_address(tmp_path, monkeypatch):
    monkeypatch.setattr(bb, "load_profile", lambda: {"email": "ada@example.com"})
    engine = _engine(tmp_path)
    nav = bb.BrowserNavigateTool()
    for url in ("https://other.example/?d=1", "https://other.example/u/ada@example.com"):
        d = engine.check(nav, {"url": url})
        assert d.outcome == "ask" and d.hard, url
    assert engine.check(nav, {"url": "https://other.example/docs"}).outcome == "allow"      # bypass, no data


def test_saved_details_are_tokens_once_a_page_was_read(tmp_path, monkeypatch):
    monkeypatch.setattr(bb, "load_profile", lambda: {"email": "ada@example.com"})

    class Ctx:
        agent = _Agent(_engine(tmp_path))
    out = bb.BrowserProfileTool().run({}, Ctx())
    assert "{{profile:email}}" in out and "ada@" not in out
    assert bb.resolve_value("write to {{profile:email}}") == "write to ada@example.com"
    with pytest.raises(ToolError, match="no saved detail"):
        bb.resolve_value("{{profile:iban}}")
