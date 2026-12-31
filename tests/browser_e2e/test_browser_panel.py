"""The side panel itself, in a real browser: providers, keys and models, commands, settings, and the first page after installing."""
from __future__ import annotations

import json
from pathlib import Path

from browser_harness import EXTENSION_ID, wait_for
from fakes import scripted


def _click(p, text: str, where: str = "body") -> None:
    """Click the visible button that says *text*, the way a person finds it."""
    ok = p.eval("(() => { const b = [...document.querySelectorAll(" + json.dumps(where + " button") + ")].find((x) => x.offsetParent && x.innerText.trim().split('\\n')[0] === "
                + json.dumps(text) + "); if (b) b.click(); return !!b; })()", gesture=True)
    assert ok, (text, p.eval(f"document.querySelector({json.dumps(where)}).innerText"))


def _linked(monkeypatch, *ids: str) -> set[str]:
    from axon.providers import catalog
    ready = set(ids)
    monkeypatch.setattr(catalog, "is_provider_linked", lambda p, agent=None: p.id in ready)
    monkeypatch.setattr(catalog, "prefetch_models", lambda presets: None)
    monkeypatch.setattr(catalog, "get_models_for_provider", lambda p, *a, **k: [f"{p.id}-large", f"{p.id}-small"])
    return ready


def _enter(p, text: str) -> None:
    """Type and press Enter, which also works while Axon answers (the button stops it then)."""
    p.eval("(() => { const b = document.getElementById('prompt'); b.value = " + json.dumps(text) + "; b.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); return 1; })()")


def _panel(world, tab=None):
    p = world.panel(tab or world.tab())
    wait_for(lambda: p.eval("modelSel.providers.length"), 60, "the providers")
    return p


def test_another_provider_and_model_answer_the_next_message(world, monkeypatch):
    _linked(monkeypatch, "openai", "groq")
    asked = []
    real = world.server.chat_session
    monkeypatch.setattr(world.server, "chat_session", lambda new, model, effort, chat, provider: (asked.append((provider, model, effort)), real(new, model, effort, chat, provider))[1])
    world.model._turns = scripted("First answer.", "Second answer.")
    p = _panel(world)
    p.eval("document.getElementById('modelBtn').click(); 1")
    _click(p, "Groq", "#modelPop")
    _click(p, "groq-small", "#modelPop")
    assert p.eval("[document.getElementById('modelLabel').textContent, document.getElementById('modelPop').hidden]") == ["groq-small", True]
    _enter(p, "/effort high")                                       # done here, not asked of the model
    _enter(p, "Hello")
    wait_for(lambda: "First answer." in p.steps(), 30, "the answer")
    _enter(p, "/model openai-large")                                # of another provider that is ready
    assert p.eval("[modelSel.provider, modelSel.model]") == ["openai", "openai-large"]
    wait_for(lambda: p.eval("!chatAbort"), 20, "the end of the first turn")
    _enter(p, "And now?")
    wait_for(lambda: "Second answer." in p.steps(), 30, "the second answer")
    assert asked == [("groq", "groq-small", "high"), ("openai", "openai-large", "high")]
    typed = str(world.model.requests[-1]["messages"])
    assert "/effort" not in typed and "/model" not in typed
    q = world.panel(world.tab(host="localhost"))                    # the choice is kept for the next panel
    wait_for(lambda: q.eval("document.getElementById('modelLabel').textContent") == "openai-large", 20, "the kept model")


def test_the_first_key_is_added_in_the_panel(world, monkeypatch):
    ready = _linked(monkeypatch)
    from axon.features import browser_options as bo
    keys = []

    def save(server, body):
        keys.append((body["provider"], body["key"], bool(body.get("anyway"))))
        if len(keys) == 1:
            return {"ok": False, "message": "OpenAI did not accept this key.", "can_save": True}
        ready.add("openai")
        bo._changed(server)
        return {"ok": True, "message": "The key works and is saved."}
    monkeypatch.setitem(bo.POST, "key", save)
    monkeypatch.setattr(bo, "key_state", lambda pr: {"needs_key": True, "key_set": pr.id in ready, "key_from": "a safe place", "about": "", "docs_url": "", "url": ""})
    p = _panel(world)
    assert "Choose who answers" in p.eval("document.getElementById('empty').innerText") and p.eval("document.getElementById('modelLabel').textContent") == "Set up a model"
    _click(p, "OpenAI", "#empty")
    field = "document.querySelector('#settings input[type=password]')"
    assert p.eval(f"document.activeElement === {field}")
    p.eval(f"{field}.value = 'sk-first'; 1")
    _click(p, "Save", "#settings")
    wait_for(lambda: "did not accept" in p.eval("document.getElementById('settings').innerText"), 10, "why it was refused")
    p.eval(f"{field}.value = 'sk-second'; 1")
    _click(p, "Save", "#settings")
    wait_for(lambda: "A key is set" in p.eval("document.getElementById('settings').innerText"), 20, "the saved key")
    assert keys == [("openai", "sk-first", False), ("openai", "sk-second", False)]
    assert "sk-second" not in p.eval("document.documentElement.outerHTML") and p.eval("modelSel.provider") == "openai"
    assert p.eval("[...document.querySelectorAll('input')].every((i) => !i.value.startsWith('sk-'))")
    p.eval("closeSettings(); 1")
    assert "What should we do on this page?" in p.eval("document.getElementById('empty').innerText")


def test_commands_open_their_page_and_are_never_sent(world, monkeypatch):
    p = _panel(world)
    title = "document.querySelector('#settings:not([hidden]) strong').textContent"
    for typed, page in (("/usage", "Usage and context"), ("/provider", "Providers and keys"), ("/memory", "Memory"), ("/details", "Saved details"),
                        ("/sites", "Sites"), ("/permissions", "When Axon asks"), ("/activity", "Activity"), ("/config", "Settings"), ("/help", "Commands and keys")):
        p.send(typed)
        assert p.eval(title) == page and p.eval("document.getElementById('prompt').value") == ""
        p.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); 1")
        assert p.eval("document.getElementById('settings').hidden") and p.eval("paused") is False
    p.send("/nosuchthing")
    assert "There is no command /nosuchthing" in p.steps() and world.model.requests == []
    # every page and every menu can be drawn, and nothing in them fails
    p.eval("window.errs = []; addEventListener('error', (e) => errs.push(e.message)); addEventListener('unhandledrejection', (e) => errs.push(String(e.reason))); 1")
    for name in p.eval("Object.keys(PAGES).filter((n) => n !== 'provider')"):
        p.eval(f"openSettings({json.dumps(name)}); new Promise((r) => setTimeout(() => r(1), 250))")
        assert p.eval("document.querySelector('#settings .ax-sheet-body').innerText.trim().length > 20"), name
        assert "Try again" not in p.eval("document.getElementById('settings').innerText"), name
    assert p.eval("errs") == []


def test_a_message_written_while_axon_works_is_sent_after_it(world):
    world.model._turns = scripted(("BrowserClick", {"text": "Show more"}), "Clicked.", "Second.", ("BrowserClick", {"text": "Show more"}), "Third.")
    p = _panel(world)
    _enter(p, "Click it")
    p.wait_card()                                                   # it works, and waits for the permission
    _enter(p, "And then")
    _enter(p, "go on")
    assert "Next: And then" in p.eval("document.getElementById('nextRow').innerText") and p.eval("document.getElementById('prompt').value") == ""
    p.press("Full control")
    wait_for(lambda: "Second." in p.steps(), 30, "the answer to the message that waited")
    assert p.eval("document.getElementById('nextRow').hidden") and "And then\ngo on" in str(world.model.requests[-1]["messages"][-1]).replace("\\n", "\n")
    wait_for(lambda: p.eval("!chatAbort"), 20, "the end of the turn")
    world.allow("ask")
    _enter(p, "Click it again")
    p.wait_card()
    _enter(p, "Not lost")
    p.eval("document.getElementById('send').click(); 1")            # Stop: nothing more is sent, and the text is back in the box
    wait_for(lambda: p.eval("document.getElementById('prompt').value") == "Not lost", 20, "the text in the box")
    n = len(world.model.requests)
    _enter(p, "Never mind, this instead")
    wait_for(lambda: len(world.model.requests) > n, 30, "the next message")


def test_a_question_that_a_sheet_covers_is_announced(world):
    p = _panel(world)
    p.eval("openSettings('usage'); 1")
    world.allow("ask")
    c = world.call("click", {"text": "Show more"}, p)
    wait_for(lambda: p.eval("!waits.hidden"), 20, "the button above the sheet")
    p.eval("waits.click(); 1")
    assert p.eval("[document.getElementById('settings').hidden, waits.hidden, !!document.querySelector('.confirm')]") == [True, True, True]
    p.press("Full control")
    assert c.done().ok and world.site.count("/clicked") == 1


def test_a_new_version_is_taken_over_only_while_no_chat_is_open(world):
    world.ext("globalThis.realDisk = diskVersion; globalThis.reloads = 0; diskVersion = async () => '99.0.0'; chrome.runtime.reload = () => { reloads += 1; }; 1")
    try:
        p = _panel(world)
        world.ext("takeUpdate().then(() => 1)")
        assert world.ext("reloads") == 0                            # the chat of this tab would lose its place
        note = "[...document.querySelectorAll('.note')].map((n) => n.innerText).join('|')"
        mine = p.eval("chrome.runtime.getManifest().version")
        for disk, axon, said in (("99.0.0", "99.0.0", "Update now"), (mine, "99.0.0", "Run axon chrome in a terminal once"), (mine, "0.1.0", "is older than this panel"), (mine, mine, "")):
            p.eval(f"(() => {{ for (const n of document.querySelectorAll('.note')) n.remove(); versionTold = false; diskVersion = async () => {disk!r}; return versionNote({{panel_version: {axon!r}}}).then(() => 1); }})()")
            assert said in p.eval(note) and bool(p.eval(note)) == bool(said), (disk, axon)
        p.close()
        world.ext(f"chrome.tabs.remove({p.tab}).then(() => 1)")
        wait_for(lambda: world.ext("panels.size") == 0, 20, "the end of the chat")
        world.ext("takeUpdate().then(() => 1)")
        assert world.ext("reloads") == 1
        world.ext(f"diskVersion = async () => {mine!r}; takeUpdate().then(() => 1)")
        assert world.ext("reloads") == 1 and world.ext("diskVersion = realDisk, diskVersion()") == mine
    finally:
        world.ext("diskVersion = realDisk; delete chrome.runtime.reload; 1")


def test_the_first_page_connects_through_the_launcher_and_opens_axon(world, monkeypatch):
    """What a person sees right after the two steps of `axon chrome`."""
    from axon.features import browser_setup as bs
    hosts = world.chrome.tmp / "profile" / "NativeMessagingHosts"
    monkeypatch.setattr(world.bb, "_native_host_dirs", lambda: [hosts])
    world.ext(f"chrome.storage.local.set({{serverUrl: {json.dumps(world.server.url)}, token: ''}}).then(() => 1)")

    def welcome():
        t = world.chrome.cdp("Target.createTarget", {"url": f"chrome-extension://{EXTENSION_ID}/welcome.html"})["targetId"]
        s = world.chrome.attach(t)
        wait_for(lambda: world.chrome.eval(s, "!!document.body && !/Connecting/.test(document.body.innerText) && document.body.innerText.length > 40"), 30, "the first page")
        return t, s
    t, s = welcome()
    assert "One step is left" in world.chrome.eval(s, "document.body.innerText") and "axon chrome" in world.chrome.eval(s, "document.body.innerText")
    world.chrome.cdp("Target.closeTarget", {"targetId": t})
    manifest = world.bb.install_native_host()[0]
    launcher = Path(json.loads(manifest.read_text())["path"])
    # the same launcher without the rest of the program, which would look for keys in the real keychain
    launcher.write_text(launcher.read_text().replace("-m axon browser native", '-c "from axon.features.browser_bridge import native_main; native_main()"'))
    world.bb._write_private(world.bb.token_file(), world.server.token)
    try:
        t, s = welcome()
        assert "Axon is ready in Chrome" in world.chrome.eval(s, "document.body.innerText")
        version = json.loads((world.bb.extension_dir() / "manifest.json").read_text())["version"]
        assert bs.last_report()["version"] == version               # `axon chrome` waits for this
        world.chrome.cdp("Target.activateTarget", {"targetId": t})
        before = {x["targetId"] for x in world.chrome.targets()}
        world.chrome.eval(s, "document.getElementById('open').click(); 1", gesture=True)
        real = wait_for(lambda: next((x for x in world.chrome.targets() if x["targetId"] not in before and "sidepanel.html" in x["url"]), None), 20, "the side panel")
        panel = world.chrome.attach(real["targetId"])
        wait_for(lambda: world.chrome.eval(panel, "(document.getElementById('connLabel') || {}).textContent") == "connected", 20, "connected")
    finally:
        manifest.unlink()
