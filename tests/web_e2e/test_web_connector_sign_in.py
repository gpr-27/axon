"""A connector that needs a sign-in gets it from the page: the button opens the provider's page in a new tab."""
import json
import time

from fake_google import FakeGoogle

ROW = "[...document.querySelectorAll('.cn')].map(r => r.innerText).find(t => t.includes('mail'))"


def test_sign_in_opens_the_providers_tab_and_the_connector_connects(app, browser):
    google = FakeGoogle()
    conf = app.env.axon_home / "mcp.json"
    before = conf.read_text("utf-8")
    conf.write_text(json.dumps({"mcpServers": {"mail": {"type": "http", "url": google.url("gmail"), "oauth": {"clientId": "id-1"}}}}), "utf-8")
    try:
        p = app.page(browser, "/")
        p.wait(f"({ROW} || '').includes('Sign in')", what="the button of a connector without a sign-in")
        p.click(".cn-act", "Sign in")
        end, tab = time.monotonic() + 20, None
        while tab is None and time.monotonic() < end:
            tab = next((t for t in browser.call("Target.getTargets")["targetInfos"] if "/authorize?" in t["url"]), None)
            p.pause(0.2)
        assert tab is not None and tab["url"].startswith(f"{google.base}/authorize?")
        google.browser(tab["url"])                                       # the person allows it there
        p.wait(f"({ROW} || '').includes('3 tools')", what="the connected server")
        browser.call("Target.closeTarget", {"targetId": tab["targetId"]})
        p.close()
    finally:
        conf.write_text(before, "utf-8")
        google.close()
