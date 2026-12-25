"""Pages that are harder than a form: apps that scroll inside, menus that open on hover, web components, adverts that hang."""
from __future__ import annotations

import time

from browser_harness import wait_for
from fakes import scripted


def _run(world, panel, action, **params):
    return world.call(action, params, panel).done()


def test_an_app_that_scrolls_inside_scrolls(world):
    world.site.pages["/app"] = """<!doctype html><title>App</title><style>html,body{height:100%;margin:0;overflow:hidden}
#app{display:flex;height:100%}nav{width:90px}main{flex:1;overflow:auto}</style><div id=app><nav>Menu</nav><main id=m></main></div>
<script>for (let i = 0; i < 90; i++) m.insertAdjacentHTML('beforeend', '<p>Row ' + i + '</p>');
m.onscroll = () => { if (!window.more && m.scrollTop + m.clientHeight > m.scrollHeight - 5) { more = 1; m.insertAdjacentHTML('beforeend', '<p>The last one</p><p>end</p>'); } };</script>"""
    world.allow("full")
    tab = world.tab("/app")
    p = world.panel(tab)
    assert "a part of the page" in _run(world, p, "scroll", direction="down").ok and world.chrome.eval(world.page(tab), "m.scrollTop") > 100
    assert "loaded more" in _run(world, p, "scroll", direction="bottom").ok
    assert "at top" in _run(world, p, "scroll", direction="top").ok
    assert "direction is" in _run(world, p, "scroll", direction="sideways").err


def test_menus_open_on_hover_and_other_kinds_of_click_work(world):
    world.site.pages["/menu"] = """<!doctype html><title>Menu</title><style>.sub{display:none}li:hover .sub{display:block}</style>
<ul><li>Products<div class=sub><a href="#pens">Pens</a></div></li></ul>
<div onmouseenter="this.lastChild.hidden=false" onmouseleave="this.lastChild.hidden=true">More<span hidden> <button type=button>Inside</button></span></div>
<div style="cursor:pointer" ondblclick="this.textContent='opened'">Folder</div>
<div style="cursor:pointer" oncontextmenu="event.preventDefault(); this.textContent='its menu'">Line</div>
<div style="cursor:pointer" onclick="this.textContent='clicked'">Plain</div>"""
    world.allow("full")
    p = world.panel(world.tab("/menu"))
    assert "Pens" in _run(world, p, "hover", text="Products").ok
    assert "#pens" in _run(world, p, "click", text="Pens").ok
    shown = _run(world, p, "hover", text="More").ok
    assert '+ ' in shown and "Inside" in shown and '- link "Pens"' in shown          # the pointer left the first menu
    assert "opened" in _run(world, p, "click", text="Folder", double=True).ok
    assert "its menu" in _run(world, p, "click", text="Line", button="right").ok
    out = _run(world, p, "click", text="Plain", button="right").ok
    assert "no menu of its own" in out and "→ clicked" not in out


def test_words_in_a_web_component_can_be_clicked_and_loading_is_waited_for(world):
    world.site.pages["/card"] = """<!doctype html><title>Card</title><x-card></x-card><script>
customElements.define('x-card', class extends HTMLElement { connectedCallback() {
  const r = this.attachShadow({mode: 'open'}); r.innerHTML = '<div id=t>Show the offer</div><p>-</p>';
  r.getElementById('t').addEventListener('click', () => { r.querySelector('p').textContent = 'Loading…'; setTimeout(() => { r.querySelector('p').textContent = 'Half price'; }, 1800); });
} });</script>"""
    world.allow("full")
    out = _run(world, world.panel(world.tab("/card")), "click", text="Show the offer").ok
    assert "Half price" in out and "Loading" not in out


def test_an_advert_that_hangs_holds_up_nothing(world):
    world.site.pages["/ad"] = "<!doctype html><p>ad</p><script>setTimeout(() => { for (;;); }, 200)</script>"
    world.site.pages["/news"] = f"""<!doctype html><title>News</title><button type=button onclick="this.textContent='second'">first</button>
<iframe src="{world.site.origin('localhost')}/ad"></iframe>"""
    world.allow("full")
    world.allow("full", "localhost")
    p = world.panel(world.tab("/news"))
    assert "second" in _run(world, p, "click", text="first").ok
    again = _run(world, p, "click", text="second")
    assert again.ok and again.seconds < 4
    assert "do not answer" in _run(world, p, "read").ok


def test_a_command_outlives_a_new_proof_of_the_connection(world):
    """Opening any other panel makes Axon prove itself again; a command that ran meanwhile was lost."""
    world.allow("full")
    p = world.panel(world.tab("/"))
    call = world.call("click", {"text": "Delete account"}, p)
    p.wait_card()
    world.ext("link = null; 1")
    p.press("Allow")
    assert call.done().ok, call.err
    wait_for(lambda: world.site.count("/deleted") == 1, 5, "the click")


def test_a_long_task_that_ends_unseen_is_told_and_a_click_opens_its_chat(world, monkeypatch):
    world.allow("full")
    world.ext("""self.told = []; self.gone = []; self.opened = [];
      chrome.notifications.create = (id, o) => { told.push([id, o.message, o.silent]); };
      chrome.sidePanel.open = async (o) => { opened.push(o.tabId); }; 1""")
    bridge, real = world.bridge, type(world.bridge).tell
    took = [45]
    monkeypatch.setattr(bridge, "tell", lambda panel, kind, **m: real(bridge, panel, kind, **{**m, "seconds": took[0]}))
    tab = world.tab("/")
    p = world.panel(tab)
    other = world.tab("/other")                          # the person looks at another tab
    p.eval("Object.defineProperty(document, 'hidden', {configurable: true, get: () => true}); document.dispatchEvent(new Event('visibilitychange')); 1")
    world.model._turns = scripted("done", "done", "done", "done")
    p.send("collect the prices")
    assert wait_for(lambda: world.ext("told"), 20, "the notification") == [[f"axon-done:{tab}", "Done: collect the prices", True]]
    world.ext(f"chrome.notifications.onClicked.dispatch('axon-done:{tab}'); 1")
    wait_for(lambda: world.ext(f"chrome.tabs.get({tab}).then((t) => t.active)"), 10, "the tab of the chat")
    assert world.ext("opened") == [tab]

    def ends(prompt):
        wait_for(lambda: not p.eval("!!chatAbort"), 20, "the end of the turn")
        p.send(prompt)
        wait_for(lambda: not p.eval("!!chatAbort"), 20, "the end")
        time.sleep(1)
        return len(world.ext("told"))
    world.ext(f"chrome.tabs.update({other}, {{active: true}}).then(() => 1)")
    took[0] = 5
    assert ends("a short one") == 1
    took[0] = 45
    world.ext("chrome.storage.local.set({notifyDone: false}).then(() => 1)")
    assert ends("switched off") == 1


def test_what_the_panel_says_when_a_provider_fails_and_trying_again(world, monkeypatch):
    p = world.panel(world.tab("/"))
    works = world.model.stream

    def fails(**k):
        raise RuntimeError("Error code: 401 - invalid api key")
        yield
    monkeypatch.setattr(world.model, "stream", fails)
    p.send("hello there")
    wait_for(lambda: "Try again" in p.steps(), 20, "the way out")
    assert "did not accept the API key" in p.steps() and "/retry" not in p.steps()
    monkeypatch.setattr(world.model, "stream", works)
    world.model._turns = scripted("Hello **you**.")
    p.eval("document.getElementById('prompt').value = 'half written'; document.querySelector('.again button').click(); 1")
    wait_for(lambda: "Hello you." in p.steps() and not p.eval("!!chatAbort"), 20, "the answer")
    assert "Try again" not in p.steps() and p.eval("document.getElementById('prompt').value") == "half written"
    assert p.eval("document.querySelector('.ans-tools').previousSibling.axText") == "Hello **you**."      # what Copy takes


def test_escape_closes_or_stops_but_never_blocks_the_next_message(world):
    p = world.panel(world.tab("/"))
    esc = "document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); 1"
    p.eval("document.getElementById('settings').hidden = false; 1")
    p.eval(esc)
    assert p.eval("document.getElementById('settings').hidden") and not p.eval("paused")
    p.eval(esc)
    assert not p.eval("paused")
    p.eval("document.getElementById('stopAll').click(); 1")
    assert p.eval("paused")
    world.model._turns = scripted("here again")
    p.send("go on")
    wait_for(lambda: "here again" in p.steps(), 20, "the answer")
    assert not p.eval("paused")


def test_an_answer_that_is_cut_off_says_so(world, monkeypatch):
    """Axon was closed in the middle of a turn: its stream ends without a result and without an error."""
    p = world.panel(world.tab("/"))
    monkeypatch.setattr(world.bb, "_stream_turn", lambda gen, emit, deeds, turn=None: emit({"type": "text_delta", "text": "Let me"}) or True)
    p.send("find the cheapest one")
    wait_for(lambda: "The connection to Axon was lost" in p.steps() and "Try again" in p.steps(), 20, "word of it")
    assert not p.eval("!!chatAbort")


def test_an_editor_keeps_its_lines_and_typing_adds_at_the_end(world):
    world.site.pages["/editor"] = "<title>Editor</title><div contenteditable aria-label=Message></div>"
    world.allow("full")
    tab = world.tab("/editor")
    p = world.panel(tab)
    ref = world.refs(p)("Message")
    assert world.call("fill", {"fields": [{"ref": ref, "value": "one\ntwo"}]}, p).done().ok
    assert world.call("type", {"ref": ref, "text": " three"}, p).done().ok
    got = world.chrome.eval(world.page(tab), "document.querySelector('div').innerText")
    assert [x for x in got.split("\n") if x] == ["one", "two three"], got
