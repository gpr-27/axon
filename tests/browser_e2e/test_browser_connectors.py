"""Connectors in the side panel: add one that needs a sign-in, sign in from its button, and the panel says when it worked."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from browser_harness import wait_for

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fake_google import FakeGoogle  # noqa: E402


@pytest.fixture
def google(monkeypatch):
    from axon.marketplace import catalog
    g = FakeGoogle()
    monkeypatch.setattr(catalog, "load_connectors", lambda data_dir=None: g.connectors())
    yield g
    g.close()


def _press(panel, label: str) -> None:
    assert panel.eval("(() => { const b = [...document.querySelectorAll('.lib-sheet button')].find((x) => x.textContent.trim() === "
                      + json.dumps(label) + "); if (b) b.click(); return !!b; })()"), (label, _sheet(panel))


def _sheet(panel) -> str:
    return panel.eval("document.querySelector('.lib-sheet').innerText")


def _sign_in_tabs(world, google) -> list[str]:
    return [t["url"] for t in world.chrome.targets() if t["type"] == "page" and t["url"].startswith(f"{google.base}/authorize?")]


def test_connectors_are_added_and_signed_in_from_the_panel(world, google):
    p = world.panel(world.tab())
    p.eval("document.getElementById('mLibrary').click(); 1")
    wait_for(lambda: "Browse" in _sheet(p), what="the list")
    p.eval("(() => { const s = document.querySelector('.lib-search input'); s.value = 'figma'; s.dispatchEvent(new Event('input')); return 1; })()")
    wait_for(lambda: "Results" in _sheet(p) and "Cannot be used from Axon yet" in _sheet(p), what="figma in the results")
    assert not p.eval("[...document.querySelectorAll('.lib-row button')].some((b) => b.textContent === 'Add')")
    p.eval("(() => { const s = document.querySelector('.lib-search input'); s.value = 'google workspace'; s.dispatchEvent(new Event('input')); return 1; })()")
    wait_for(lambda: "Gmail" in _sheet(p) and "Figma" not in _sheet(p), what="google in the results")
    _press(p, "Add")
    assert "Open console.cloud.google.com and choose" in _sheet(p) and "/mcp login" not in _sheet(p)
    p.eval("(() => { for (const i of document.querySelectorAll('.lib-form input[type=password]')) i.value = 'id-1.apps.googleusercontent.com';"
           " for (const b of [...document.querySelectorAll('.lib-pick input')].slice(3)) b.checked = false;"
           " document.querySelector('.lib-form').requestSubmit(); return 1; })()")
    wait_for(lambda: "Sign in once to use it." in p.steps(), what="the added connectors")
    assert "right away" not in p.steps() and "Installed Gmail, Google Calendar, Google Drive. Sign-in needed" in _sheet(p)
    p.eval("(() => { const s = document.querySelector('.lib-search input'); s.value = ''; s.dispatchEvent(new Event('input')); return 1; })()")
    wait_for(lambda: "Axon can use it after you sign in." in _sheet(p), what="the connectors among yours")
    google.invalid = {s for c in google.connectors() if c.id == "gmail" for s in c.setup.oauth["scopes"].split()}
    _press(p, "Sign in")                                            # of the first one, gmail, alone
    first = wait_for(lambda: _sign_in_tabs(world, google), what="the provider's tab")
    google.browser(first[-1])
    wait_for(lambda: "scopes were invalid" in _sheet(p), what="why it did not work")
    google.invalid = set()
    everyone = p.eval("[...document.querySelectorAll('.lib-sheet button')].map((b) => b.textContent).find((t) => t.startsWith('Sign in to all'))")
    _press(p, everyone)
    google.browser(wait_for(lambda: [u for u in _sign_in_tabs(world, google) if u not in first], what="a second tab")[-1])
    wait_for(lambda: "Signed in." in _sheet(p), what="the finished sign-in")
    assert everyone == "Sign in to all 3 at once"
    assert "Axon can use it after you sign in." not in _sheet(p) and "Sign in to all" not in _sheet(p)
