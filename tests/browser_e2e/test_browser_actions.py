"""What Axon in Chrome does to a page, checked in a real browser: references, targets, risk, receipts, tabs, dialogs,
downloads and sign-in steps (docs/engineering/research/browser.md, sections 2.3 to 2.9)."""
from __future__ import annotations

from browser_harness import wait_for

ROW = "<button type=button onclick=\"fetch('/hit-{n}')\">{n}</button>"


def _buttons(title, *names):
    return f"<!doctype html><title>{title}</title>" + "".join(ROW.format(n=n) for n in names)


# ─── references belong to one document ────────────────────────────────────

def test_a_reference_from_the_page_before_never_hits_the_new_page(world):
    world.site.pages.update({"/a": _buttons("A", "one", "two"), "/b": _buttons("B", "three", "four")})
    world.allow("full")
    p = world.panel(world.tab("/a"))
    old = world.refs(p)("two")
    assert world.call("navigate", {"url": world.site.origin() + "/b"}, p).done().ok
    new = world.refs(p)                                          # the new page has been read: its numbering has started
    for action, params in (("click", {"ref": old}), ("key", {"ref": old, "key": " "}), ("hover", {"ref": old}),
                           ("wait", {"ref": old, "timeout_ms": 9000}), ("scroll", {"ref": old})):
        c = world.call(action, params, p).done()
        assert "stale" in c.err and "read the page again" in c.err.lower(), (action, c.ok, c.err)
        assert c.seconds < 5
    c = world.call("fill", {"fields": [{"ref": old, "value": "x"}]}, p).done()
    assert "stale" in (c.ok or c.err) and "✓" not in (c.ok or c.err)
    assert not [h for h in world.site.hits if h.startswith("/hit-")]
    assert world.call("click", {"ref": new("four")}, p).done().ok
    wait_for(lambda: world.site.count("/hit-four") == 1, 5, "the click with the new reference")


def test_a_reference_survives_nothing_but_its_own_document(world):
    """A reload gives a new document with the same address and the same elements, and a reference without its document
    mark (made up, or from an older version) names nothing."""
    world.site.pages["/a"] = _buttons("A", "one", "two")
    world.allow("full")
    tab = world.tab("/a")
    p = world.panel(tab)
    old = world.refs(p)("one")
    world.ext(f"chrome.tabs.reload({tab}).then(() => 1)")
    wait_for(lambda: world.site.count("/a") == 2 and world.ext(f"chrome.tabs.get({tab}).then((t) => t.status)") == "complete", 20, "the reload")
    world.read(p)
    assert "stale" in world.call("click", {"ref": old}, p).done().err
    assert "stale" in world.call("click", {"ref": "e1"}, p).done().err
    assert not [h for h in world.site.hits if h.startswith("/hit-")]


def test_an_element_that_now_shows_something_else_is_stale(world):
    """Lists reuse their rows: the same element, another person."""
    world.site.pages["/list"] = """<!doctype html><title>List</title><table>
<tr><td id=who>Alice</td><td><button type=button onclick="fetch('/removed')">Open</button></td></tr></table>
<button id=b type=button onclick="fetch('/b'); this.textContent = 'Second'">First</button>"""
    world.allow("full")
    tab = world.tab("/list")
    p = world.panel(tab)
    ref = world.refs(p)
    world.chrome.eval(world.page(tab), "document.getElementById('who').textContent = 'Bob'; 1")
    c = world.call("click", {"ref": ref("Open")}, p).done()
    assert "stale" in c.err and world.site.count("/removed") == 0
    assert world.call("click", {"ref": world.refs(p)("Open")}, p).done().ok
    wait_for(lambda: world.site.count("/removed") == 1, 5, "the click after reading again")
    # Axon's own click changed the name, and its answer says so: the reference stays good
    assert world.call("click", {"ref": ref("First")}, p).done().ok
    assert world.call("click", {"ref": ref("First")}, p).done().ok
    wait_for(lambda: world.site.count("/b") == 2, 5, "the second click")


def test_filling_one_field_of_a_row_does_not_make_the_next_one_stale(world):
    world.site.pages["/order"] = """<!doctype html><title>Order</title><table><tr><td>Pens</td><td><input id=q aria-label=Quantity
oninput="document.getElementById('sum').textContent = this.value * 3"></td><td><input id=n aria-label=Note></td><td id=sum>0</td></tr></table>"""
    world.allow("full")
    tab = world.tab("/order")
    p = world.panel(tab)
    ref = world.refs(p)
    c = world.call("fill", {"fields": [{"ref": ref("Quantity"), "value": "4"}, {"ref": ref("Note"), "value": "blue"}]}, p).done()
    assert c.ok.count("✓") == 2, c.ok
    assert world.chrome.eval(world.page(tab), "[sum.textContent, n.value].join()") == "12,blue"
