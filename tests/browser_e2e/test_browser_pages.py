"""Pages that are harder than a form: apps that scroll inside, menus that open on hover, web components, adverts that hang."""
from __future__ import annotations

from browser_harness import wait_for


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
