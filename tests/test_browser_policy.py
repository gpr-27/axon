"""The server asks about risky browser actions itself (BR-6, BR-11), whatever the extension does."""
from __future__ import annotations

import re

from axon import untrusted
from axon.config import Settings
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


def test_the_words_are_those_of_the_page_engine():
    js = (bb.extension_dir() / "content.js").read_text(encoding="utf-8")
    for name, pattern in (("RISKY", browser_policy.RISKY), ("RISKY2", browser_policy.RISKY2)):
        found = re.search(rf"^  const {name} = /(.*)/i;$", js, re.M)
        assert found and found.group(1) == pattern.pattern, name
