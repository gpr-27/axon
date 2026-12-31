"""One chat and the tabs it opened: they share one conversation and one worker, and the panel lists them."""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from pathlib import Path

from browser_harness import EXTENSION_ID, Panel, wait_for
from fakes import scripted

NEXT = "<!doctype html><title>Second page</title><p>words of the second page</p><button type=button onclick=\"fetch('/in-second')\">Inside</button>"
OPENER = '<!doctype html><title>First page</title><a target=_blank href="/second">Go on</a> words of the first page'


def _sites(world):
    world.site.pages.update({"/first": OPENER, "/second": NEXT})
    world.allow("full")


def _open(world, panel, path="/second", host="127.0.0.1"):
    """The model opens a page in a new tab; the number of that tab."""
    out = world.call("navigate", {"url": world.site.origin(host) + path, "new_tab": True}, panel).done()
    assert out.ok, out.err
    return int(out.ok.split("tab_id: ")[1].split()[0])


def _front(world, tab):
    world.ext(f"chrome.tabs.update({tab}, {{active: true}}).then(() => 1)")


def _shared(world, home, tab):
    """What Chrome opens when the person clicks the Axon icon in a tab of the chat."""
    path = world.ext(f"chrome.sidePanel.getOptions({{tabId: {tab}}}).then((o) => o.path)")
    assert path == (f"sidepanel.html?tab={home}&at={tab}" if tab != home else f"sidepanel.html?tab={home}")
    target = world.chrome.cdp("Target.createTarget", {"url": f"chrome-extension://{EXTENSION_ID}/{path}", "background": True})["targetId"]
    p = Panel(world, home, target)
    wait_for(lambda: p.eval("typeof others === 'number' && others > 0 && connected"), 20, "the second page of the panel")
    return p


def _last(world):
    return str(world.model.requests[-1]["messages"][-1])


def _hold(world):
    """The model waits until the returned event is set."""
    go, answer = threading.Event(), world.model.stream

    def slow(**kw):
        go.wait(30)
        yield from answer(**kw)
    world.model.stream = slow
    return go


# ─── the working tab ──────────────────────────────────────────────────────

def test_the_chat_goes_on_in_the_tab_it_opened_and_is_told_about_the_others(world):
    _sites(world)
    home = world.tab("/first")
    p = world.panel(home)
    world.model._turns = scripted(("BrowserNavigate", {"url": world.site.origin() + "/second", "new_tab": True}),
                                  ("BrowserRead", {"mode": "text"}), "opened", "yes")
    p.send("open the second page")
    wait_for(lambda: len(world.model.requests) == 3 and "opened" in p.steps(), 40, "the turn")
    assert "words of the second page" in _last(world) and "words of the first page" not in _last(world)
    second = p.eval("working")
    assert second != home and p.eval("ownTabs") == [home, second]

    wait_for(lambda: not p.eval("!!chatAbort"), 10, "the end of the turn")
    p.send("can you access the first page from here?")           # sent with the new tab in front
    wait_for(lambda: len(world.model.requests) == 4, 20, "the second message")
    line = _last(world).split("[Active tab: ")[1]
    assert line.startswith(f"tab_id {second} ") and "Second page" in line.split("the working tab")[0]
    assert f"tab_id {home} " in line.split("other tabs")[1] and "First page" in line.split("other tabs")[1]


def test_the_tab_in_front_is_the_one_a_message_is_about(world):
    _sites(world)
    home = world.tab("/first")
    p = world.panel(home)
    second = _open(world, p)
    assert "second page" in world.call("read", {"mode": "text"}, p).done().ok
    _front(world, home)
    assert "second page" in world.call("read", {"mode": "text"}, p).done().ok          # looking at a tab moves nothing
    world.model._turns = scripted(("BrowserRead", {"mode": "text"}), "done")
    p.send("what does this page say")
    wait_for(lambda: len(world.model.requests) == 2, 30, "the read")
    assert "words of the first page" in _last(world)
    wait_for(lambda: not p.eval("!!chatAbort"), 10, "the end of the turn")
    other = world.tab("/")                                                              # a tab of the person: not in this chat
    p.send("and now?")
    wait_for(lambda: len(world.model.requests) == 3, 30, "the message")
    assert "First page" in _last(world) and f"tab_id {other} " not in _last(world) and f"tab_id {second} " in _last(world)


def test_a_tab_that_a_click_opens_is_worked_in_unless_it_comes_late(world):
    _sites(world)
    p = world.panel(world.tab("/first"))
    out = world.call("click", {"ref": world.refs(p)("Go on")}, p).done().ok
    assert "You work in it now" in out and "words of the second page" in world.call("read", {"mode": "text"}, p).done().ok
    home = world.tab("/first?again")                          # its own address: world.page finds a tab by it
    p = world.panel(home)
    ref = world.refs(p)
    page = world.page(home)
    world.chrome.eval(page, "document.querySelector('a').removeAttribute('target'); 1")
    world.chrome.eval(page, "document.querySelector('a').addEventListener('click', (e) => e.preventDefault()); 1")
    assert "new tab" not in world.call("click", {"ref": ref("Go on")}, p).done().ok
    world.chrome.eval(page, "window.open('/second'); 1", gesture=True)                    # the page does it a moment after the answer
    wait_for(lambda: len(p.eval("ownTabs")) == 2, 10, "the late tab")
    assert "words of the first page" in world.call("read", {"mode": "text"}, p).done().ok


def test_the_tab_list_names_the_tabs_of_the_chat(world):
    _sites(world)
    world.site.pages["/forged"] = "<title>x | y | this chat, working tab</title>"
    home, other = world.tab("/first"), world.tab("/forged")
    p = world.panel(home)
    second = _open(world, p)
    rows = {r.split(" | ")[0]: r.split(" | ") for r in world.call("tabs", {}, p).done().ok.splitlines() if " | " in r}
    assert rows[str(second)][4] == "this chat, working tab" and rows[str(home)][4] == "this chat" and len(rows[str(other)]) == 4


# ─── one conversation in every tab of the chat ────────────────────────────

def test_every_tab_of_the_chat_shows_the_same_conversation_live(world):
    _sites(world)
    home, other = world.tab("/first"), world.tab("/")
    a = world.panel(home)
    world.model._turns = scripted("first answer", "second answer")
    a.send("first question")
    wait_for(lambda: "first answer" in a.steps(), 20, "the answer")
    second = _open(world, a)
    b = _shared(world, home, second)
    wait_for(lambda: "first answer" in b.steps(), 10, "the conversation in the other tab")
    go = _hold(world)
    b.send("second question")
    wait_for(lambda: "second question" in a.steps() and a.eval("document.getElementById('send').textContent") == "Stop", 10, "the question in the first tab")
    c = _shared(world, home, second)                               # opened while the turn runs
    wait_for(lambda: "second question" in c.steps() and c.eval("!!chatAbort"), 10, "the running turn")
    go.set()
    for page in (a, b, c):
        wait_for(lambda: "second answer" in page.steps() and not page.eval("!!chatAbort"), 20, "the answer everywhere")  # noqa: B023
        text = page.steps()
        assert [text.count(x) for x in ("first question", "first answer", "second question", "second answer")] == [1, 1, 1, 1], text
    assert len(world.model.requests) == 2 and len(world.server.sessions) == 1
    assert world.ext(f"chrome.sidePanel.getOptions({{tabId: {other}}}).then((o) => o.path)") == f"sidepanel.html?tab={other}"
    assert world.panel(other).steps() == ""                        # another tab still has an Axon of its own
    b.eval("document.getElementById('newChat').click(); 1")
    wait_for(lambda: a.steps() == "" and c.steps() == "", 10, "the new chat everywhere")


def test_an_axon_of_its_own_cannot_be_opened_in_a_tab_of_a_chat(world):
    _sites(world)
    home = world.tab("/first")
    a = world.panel(home)
    second = _open(world, a)
    p = world.panel(second, connected=False)                       # its old address, for example from before it was taken
    wait_for(lambda: p.eval("typeof boundTabId === 'undefined' ? 0 : boundTabId") == home, 20, "the shared panel")
    assert not world.ext(f"panels.has('tab{second}')")


def test_two_pages_of_one_panel_never_send_or_answer_twice(world):
    _sites(world)
    world.site.pages["/second"] = NEXT + "<button type=button onclick=\"fetch('/deleted')\">Delete account</button>"
    home = world.tab("/first")
    a = world.panel(home)
    b = _shared(world, home, _open(world, a))
    go = _hold(world)
    world.model._turns = scripted("one", "two")
    a.eval("document.getElementById('prompt').value = 'from a'; 1")
    b.eval("document.getElementById('prompt').value = 'from b'; 1")
    threads = [threading.Thread(target=p.eval, args=("document.getElementById('send').click(); 1",)) for p in (a, b)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    wait_for(lambda: a.eval("!!chatAbort") and b.eval("!!chatAbort"), 10, "one turn in both")
    go.set()
    wait_for(lambda: "one" in a.steps() and "one" in b.steps(), 20, "the answer")
    time.sleep(1)
    assert len(world.model.requests) == 1
    assert sorted(p.eval("document.getElementById('prompt').value") for p in (a, b))[0] == ""      # what was not sent is still there
    assert any(p.eval("document.getElementById('prompt').value") for p in (a, b))

    call = world.call("click", {"ref": world.refs(a)("Delete account")}, a)
    assert "Delete account" in a.wait_card() and "Delete account" in b.wait_card()
    b.press("Allow")
    wait_for(lambda: a.cards() == [] and b.cards() == [], 10, "the card to close in both")
    assert call.done().ok
    time.sleep(0.5)
    assert world.site.count("/deleted") == 1


def test_stop_in_one_tab_ends_the_turn_in_all_of_them(world):
    _sites(world)
    home = world.tab("/first")
    a = world.panel(home)
    b = _shared(world, home, _open(world, a))
    world.model._turns = scripted(("BrowserAct", {"action": "wait", "ms": 9000}), "never")
    a.send("wait here")
    wait_for(lambda: world.model.requests and b.eval("!!chatAbort") and world.ext(f"!!panels.get('{a.id}').executor.current"), 20, "the turn")
    b.eval("document.getElementById('send').click(); 1")
    wait_for(lambda: not a.eval("!!chatAbort") and not b.eval("!!chatAbort"), 5, "the end in both")
    assert len(world.model.requests) == 1 and "stopped" in a.steps() and "stopped" in b.steps()
    world.model._turns = scripted("again")
    b.send("go on")                                                # and the chat is free for the next message
    wait_for(lambda: "again" in a.steps() and "again" in b.steps(), 20, "the next answer")


def test_another_tab_takes_over_when_the_panel_that_ran_the_turn_is_closed(world, tmp_path):
    from axon.runtime.daemon import DaemonServer
    daemon = DaemonServer(0, tmp_path / "ws")
    world.server.daemon = daemon
    try:
        _sites(world)
        home = world.tab("/first")
        a = world.panel(home)
        b = _shared(world, home, _open(world, a))
        go = _hold(world)
        world.model._turns = scripted("the end of it")
        a.send("a long task")
        wait_for(lambda: "a long task" in b.steps(), 20, "the turn in both")
        world.ext(f"chrome.tabs.remove({home}).then(() => 1)")     # the first tab of the chat, and its panel with it
        a.close()
        wait_for(lambda: b.eval("lead"), 20, "the other page to take over")
        go.set()
        wait_for(lambda: "the end of it" in b.steps() and not b.eval("!!chatAbort"), 20, "the answer")
        assert b.steps().count("a long task") == 1
    finally:
        daemon.shutdown_runs()
        daemon.server_close()


# ─── tabs that close, and a worker that restarts ──────────────────────────

def test_the_chat_lives_as_long_as_one_of_its_tabs(world):
    _sites(world)
    home = world.tab("/first")
    p = world.panel(home)
    second, third = _open(world, p), _open(world, p, "/", "localhost")
    world.ext(f"chrome.tabs.remove({third}).then(() => 1)")        # the one it works in
    wait_for(lambda: p.eval("ownTabs") == [home, second] and p.eval("working") == home, 10, "the closed tab to leave the list")
    told = world.call("click", {"ref": "e1"}, p).done().err          # meant for the closed page: not done somewhere else
    assert "was closed" in told and f"tab_id {home}" in told
    assert "first page" in world.call("read", {"mode": "text"}, p).done().ok
    world.ext(f"chrome.tabs.remove({home}).then(() => 1)")
    wait_for(lambda: p.eval("ownTabs") == [second], 10, "the first tab to leave the list")
    assert "was closed" in world.call("read", {"mode": "text"}, p).done().err
    assert "second page" in world.call("read", {"mode": "text"}, p).done().ok
    world.ext(f"chrome.tabs.remove({second}).then(() => 1)")
    wait_for(lambda: not world.ext(f"panels.has('{p.id}')"), 10, "the end of the chat")


def test_the_tabs_of_a_chat_survive_a_restart_of_the_worker(world):
    _sites(world)
    home = world.tab("/first")
    p = world.panel(home)
    world.call("click", {"ref": world.refs(p)("Go on")}, p).done()
    second = wait_for(lambda: p.eval("working !== boundTabId && working"), 10, "the new tab")
    worker = next(t for t in world.chrome.targets() if t["type"] == "service_worker" and EXTENSION_ID in t["url"])
    world.chrome.cdp("Target.closeTarget", {"targetId": worker["targetId"]})
    time.sleep(0.5)
    world.tab("/")                                                 # any tab event wakes it
    world.sw = world._worker()
    wait_for(lambda: world.bridge.panel_connected(p.id), 20, "the worker to poll")
    ref = next(r.split(" |")[0] for r in world.read(p).splitlines() if "| Inside |" in r)
    c = world.call("click", {"ref": ref}, p).done()
    assert c.ok and world.site.count("/in-second") == 1, (c.err, c.ok)
    assert world.ext(f"panelPath({second})") == f"sidepanel.html?tab={home}&at={second}"
    world.allow("read")                                            # the page that opened it still sets the limits
    world.allow("full", "localhost")
    world.ext(f"chrome.tabs.update({second}, {{url: {json.dumps(world.site.origin('localhost') + '/second')}}}).then(() => 1)")
    wait_for(lambda: "localhost" in world.ext(f"chrome.tabs.get({second}).then((t) => t.status === 'complete' ? t.url : '')"), 10, "the other site")
    assert "opened from " + world.site.origin() in world.call("click", {"ref": "e1"}, p).done().err


# ─── closing a tab ────────────────────────────────────────────────────────

def test_axon_closes_only_a_tab_it_opened(world):
    _sites(world)
    mine = world.tab("/")                                          # the person's own tab
    home = world.tab("/first")
    p = world.panel(home)
    other = world.panel(mine)
    theirs = _open(world, other)
    second = _open(world, p)
    for tab, why in ((mine, "not one of them"), (theirs, "not one of them"), (home, "started in that tab"), (999999, "no such tab")):
        assert why in world.call("close", {"tab_id": tab}, p).done().err
    assert "last tab" not in world.call("tabs", {}, p).done().ok
    out = world.call("close", {"tab_id": second}, p).done().ok
    assert f"Closed tab_id {second}" in out and "Second page" in out and f"You work in tab_id {home} now" in out and p.cards() == []
    assert "words of the first page" in world.call("read", {"mode": "text"}, p).done().ok      # it knows: no "was closed" here
    left = world.ext("chrome.tabs.query({}).then((t) => t.map((x) => x.id))")
    assert second not in left and {mine, home, theirs} <= set(left)
    last = _open(world, p)
    world.ext(f"chrome.tabs.remove({home}).then(() => 1)")
    wait_for(lambda: p.eval("ownTabs") == [last], 10, "the first tab to go")
    assert "last tab" in world.call("close", {"tab_id": last}, p).done().err


def test_a_page_with_something_unsaved_is_not_closed_without_the_person(world):
    _sites(world)
    world.site.pages["/draft"] = "<title>Draft</title><script>onbeforeunload = () => 'You have unsaved changes';</script>"
    world.site.pages["/draft2"] = "<title>Draft two</title><script>addEventListener('beforeunload', (e) => e.preventDefault());</script>"
    p = world.panel(world.tab("/first"))
    for path in ("/draft", "/draft2"):
        tab = _open(world, p, path)
        c = world.call("close", {"tab_id": tab}, p)
        assert "not saved" in p.wait_card() and "Draft" in p.cards()[0]
        p.press("Deny")
        assert "denied" in c.done().err and world.ext(f"chrome.tabs.get({tab}).then(() => true, () => false)")
    c = world.call("close", {"tab_id": tab}, p)
    p.wait_card()
    p.press("Allow")
    assert f"Closed tab_id {tab}" in c.done().ok
    world.allow("off", "127.0.0.1")                                # a page Axon may not look into: it cannot know
    c = world.call("close", {"tab_id": p.eval("ownTabs")[1]}, p)
    assert "cannot see" in p.wait_card()
    p.press("Deny")
    assert "denied" in c.done().err


# ─── the header ───────────────────────────────────────────────────────────

LONG = "<!doctype html><title>&lt;img src=x onerror=\"document.title='run'\"&gt; A very long title of a page about films, tickets and seats in the city</title>x"


def _shot(p, name, width):
    """Pictures for a person to look at: only when AXON_SHOTS names a folder."""
    p.world.chrome.cdp("Emulation.setDeviceMetricsOverride", {"width": width, "height": 640, "deviceScaleFactor": 2, "mobile": False}, p.session)
    time.sleep(0.4)
    if os.environ.get("AXON_SHOTS"):
        data = p.world.chrome.cdp("Page.captureScreenshot", {"format": "png"}, p.session)["data"]
        (Path(os.environ["AXON_SHOTS"]) / f"tabs-{name}-{width}.png").write_bytes(base64.b64decode(data))


def test_the_header_lists_the_tabs_and_a_click_shows_one(world):
    _sites(world)
    world.site.pages["/long"] = LONG
    home = world.tab("/first")
    p = world.panel(home)
    world.model._turns = scripted("I opened it. The page lists three films for tonight.")
    p.send("Which films are on tonight?")
    wait_for(lambda: "three films" in p.steps() and not p.eval("!!chatAbort"), 20, "the answer")
    assert p.eval("document.getElementById('tabs').hidden && document.getElementById('siteFor').hidden")      # one tab: as compact as before
    for width in (320, 420):
        _shot(p, "one", width)
    second, third = _open(world, p), _open(world, p, "/long", "localhost")
    rows = "[...document.querySelectorAll('#tabs button')].map((b) => [Number(b.dataset.tab), b.getAttribute('aria-current'), b.querySelector('.tab-title').textContent])"
    wait_for(lambda: [r[:2] for r in p.eval(rows)] == [[home, None], [second, None], [third, "true"]] and "films" in p.eval(rows)[2][2], 10, "three tabs")
    assert "<img src=x" in p.eval(rows)[2][2] and p.eval("document.querySelectorAll('#tabs img').length") == 0     # a title is only text
    site = f"localhost:{world.site.port}"
    assert p.eval("document.getElementById('origin').textContent") == site and not p.eval("document.getElementById('siteFor').hidden")
    assert p.eval("document.getElementById('level').getAttribute('aria-label')") == f"Axon permission on http://{site}"
    for width in (320, 420):
        _shot(p, "three", width)
        assert p.eval("document.documentElement.scrollWidth <= innerWidth && document.querySelector('header').offsetHeight < 200")
        assert p.eval("[...document.querySelectorAll('#tabs button, #tabs .tab-site, #level, #stopAll, #send')].every((b) => b.getBoundingClientRect().right <= innerWidth)")
        assert p.eval("(() => { const o = document.getElementById('origin'); return o.scrollWidth <= o.clientWidth; })()"), "the site of the permission is cut off"

    before = {t["targetId"] for t in world.chrome.targets()}
    p.eval(f"document.querySelector('[data-tab=\"{second}\"]').click(); 1", gesture=True)
    wait_for(lambda: world.ext(f"chrome.tabs.get({second}).then((t) => t.active)"), 10, "the tab in front")
    real = wait_for(lambda: next((t for t in world.chrome.targets() if t["targetId"] not in before and "sidepanel.html" in t["url"]), None), 20, "its side panel")
    assert real["url"].endswith(f"?tab={home}&at={second}")        # the shared one, without a click on the icon
    s = world.chrome.attach(real["targetId"])
    wait_for(lambda: "three films" in world.chrome.eval(s, "(document.getElementById('messages') || {}).innerText || ''"), 20, "the conversation there")
    wait_for(lambda: world.chrome.eval(s, "document.querySelector('#tabs [aria-current]').dataset.tab") == str(second), 10, "the mark on that tab")
    p.eval("document.getElementById('level').value = 'read'; document.getElementById('level').dispatchEvent(new Event('change')); 1")
    wait_for(lambda: world.ext("chrome.storage.local.get('siteLevels').then((v) => v.siteLevels['" + world.site.origin() + "'])") == "read", 10, "the level of the site shown")


def test_a_question_in_a_tab_without_a_panel_is_announced(world):
    _sites(world)
    p = world.panel(world.tab("/"))                                # this page is not in front, as the panel of a left tab
    second = _open(world, p)
    call = world.call("click", {"ref": "e1", "tab_id": world.tab("/")}, p).done()
    assert "another Axon" in call.err
    world.ext("chrome.storage.local.remove('siteLevels').then(() => 1)")
    c = world.call("read", {}, p)
    p.wait_card()
    assert world.ext("chrome.action.getBadgeText({})") == "?" and world.ext(f"panels.get('{p.id}').note") == f"axon-wait:{second}"
    p.press("Full control")
    assert c.done().ok
    wait_for(lambda: world.ext("chrome.action.getBadgeText({})") == "", 5, "the badge to go")
