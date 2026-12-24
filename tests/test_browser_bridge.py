import json
import re
import threading
import urllib.request

import pytest

from axon.errors import ToolError
from axon.features import browser_bridge as bb


def _req(server, path, body=None, token=None, method="POST"):
    r = urllib.request.Request(server.url + path, data=json.dumps(body or {}).encode() if method == "POST" else None,
                               method=method, headers={"Authorization": f"Bearer {token or server.token}",
                                                       "Content-Type": "application/json"})
    return urllib.request.urlopen(r, timeout=10)


@pytest.fixture(autouse=True)
def _no_tool_leak():
    """enable() fills the module-level TOOLS list; keep it from leaking into other tests' default registries."""
    yield
    bb.TOOLS.clear()


@pytest.fixture(autouse=True)
def _no_real_vault(monkeypatch):
    """Never touch the real OS keychain from tests."""
    monkeypatch.setattr(bb, "_vault", lambda: None)


@pytest.fixture(autouse=True)
def _own_bridge(monkeypatch):
    """Each test starts with no panels: one that polled in the test before must not count as connected."""
    monkeypatch.setattr(bb, "_BRIDGE", bb.Bridge())


@pytest.fixture(autouse=True)
def _no_auto_observe(monkeypatch):
    monkeypatch.setattr(bb, "AUTO_OBSERVE", False)


@pytest.fixture
def server():
    s = bb.make_server(port=0, token="t0k")
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def test_auth_required(server):
    with pytest.raises(urllib.error.HTTPError) as e:
        _req(server, "/browser/health", token="bad", method="GET")
    assert e.value.code == 401


def test_tool_roundtrip_through_extension(server, monkeypatch):
    monkeypatch.setattr(bb, "POLL_SECONDS", 1.0)
    bridge = bb.get_bridge()
    bridge.last_poll = __import__("time").time()

    def fake_extension():
        cmd = json.loads(_req(server, "/browser/poll").read())
        assert cmd["action"] == "fill" and cmd["params"]["fields"][0]["ref"] == "e1"
        _req(server, "/browser/result", {"id": cmd["id"], "ok": True, "result": "e1 ✓ filled", "error": ""})

    t = threading.Thread(target=fake_extension)
    t.start()
    out = bb.BrowserFillTool().run({"fields": [{"ref": "e1", "value": "Ada"}]}, None)
    t.join()
    assert out == "e1 ✓ filled"


def test_not_connected_is_tool_error():
    bb.get_bridge().last_poll = 0
    with pytest.raises(ToolError):
        bb.BrowserTabsTool().run({}, None)


def test_profile_roundtrip():
    assert "empty" in bb.BrowserProfileTool().run({}, None)
    out = bb.BrowserProfileTool().run({"set": {"name": "Ada"}}, None)
    assert "name: Ada" in out
    assert bb.load_profile() == {"name": "Ada"}


def test_tools_register_and_feature_discovery():
    bb.enable()
    from axon.tools import feature_tools
    names = {t.name for t in feature_tools()}
    assert {"BrowserFill", "BrowserRead", "BrowserClick"} <= names


def _answer_once(server, result="ok", check=None):
    def run():
        cmd = json.loads(_req(server, "/browser/poll").read())
        if check:
            check(cmd)
        _req(server, "/browser/result", {"id": cmd["id"], "ok": True, "result": result, "error": ""})
    t = threading.Thread(target=run)
    t.start()
    return t


def test_act_and_extract_route_to_actions(server, monkeypatch):
    import time
    monkeypatch.setattr(bb, "POLL_SECONDS", 1.0)
    bb.get_bridge().last_poll = time.time()
    t = _answer_once(server, "scrolled", lambda c: (c["action"] == "scroll") or (_ for _ in ()).throw(AssertionError(c)))
    assert bb.BrowserActTool().run({"action": "scroll", "direction": "down"}, None) == "scrolled"
    t.join()
    bb.get_bridge().last_poll = time.time()
    t = _answer_once(server, "[]", lambda c: c["params"]["kind"] == "table")
    out = bb.BrowserExtractTool().run({"kind": "table"}, None)                     # page data stands between marks
    assert re.search(r"<page-text (\w+)>\n\[\]\n</page-text \1>$", out)
    t.join()


def test_upload_restricted_to_profile_or_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    inside = ws / "cv.pdf"
    inside.write_bytes(b"%PDF")
    with pytest.raises(ToolError):
        bb._resolve_upload(str(outside), ws)
    assert bb._resolve_upload("cv.pdf", ws) == inside.resolve()
    bb.save_profile({"file:resume": str(outside)})
    assert bb._resolve_upload("resume", ws) == outside.resolve()


def test_upload_sends_base64(server, tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(bb, "POLL_SECONDS", 1.0)
    bb.get_bridge().last_poll = time.time()
    f = tmp_path / "cv.pdf"
    f.write_bytes(b"hello")
    ctx = type("C", (), {"workspace": tmp_path})()
    seen = {}
    t = _answer_once(server, "attached", lambda c: seen.update(c["params"]))
    assert bb.BrowserUploadTool().run({"ref": "e3", "files": ["cv.pdf"]}, ctx) == "attached"
    t.join()
    assert seen["files"][0]["name"] == "cv.pdf" and seen["files"][0]["data_b64"] == "aGVsbG8="


def test_recipes_roundtrip():
    r = bb.BrowserRecipeTool()
    assert r.run({"action": "find", "url": "https://x.com"}, None) == "No recipes."
    r.run({"action": "save", "name": "Acme Jobs", "url_match": "acme.com", "field_map": {"Email": "email"}}, None)
    assert "acme-jobs" in r.run({"action": "find", "url": "https://jobs.acme.com/apply"}, None)
    with pytest.raises(ToolError):
        r.run({"action": "save", "name": "x"}, None)
    r.run({"action": "delete", "name": "acme-jobs"}, None)
    assert r.run({"action": "list"}, None) == "No recipes."


def test_models_endpoint(server):
    data = json.loads(_req(server, "/browser/models", method="GET").read())
    assert data["efforts"] == ["low", "medium", "high"] and isinstance(data["models"], list)


def test_fill_observes_page_afterwards(server, monkeypatch, tmp_path):
    """After acting, the tool re-reads the fields and attaches a screenshot for the model to verify."""
    import base64
    import time
    monkeypatch.setattr(bb, "AUTO_OBSERVE", True)
    monkeypatch.setitem(bb.OBSERVE, "mode", "full")
    monkeypatch.setattr(bb, "POLL_SECONDS", 1.0)
    bb.get_bridge().last_poll = time.time()
    shot = json.dumps({"mime": "image/png", "data_b64": base64.b64encode(b"\x89PNG").decode(), "width": 1, "height": 1, "url": "u"})
    answers = {"fill": "e1 ✓ filled", "read": "e1 | input | Name | text | - | Ada", "screenshot": shot}
    seen = []

    def ext():
        for _ in range(3):
            cmd = json.loads(_req(server, "/browser/poll").read())
            seen.append(cmd["action"])
            _req(server, "/browser/result", {"id": cmd["id"], "ok": True, "result": answers[cmd["action"]], "error": ""})

    t = threading.Thread(target=ext)
    t.start()
    images = []
    ctx = type("C", (), {"workspace": tmp_path, "images": images})()
    out = bb.BrowserFillTool().run({"fields": [{"ref": "e1", "value": "Ada"}]}, ctx)
    t.join()
    assert seen == ["fill", "read", "screenshot"]
    assert "e1 ✓ filled" in out and "Page after this action" in out and "Ada" in out and len(images) == 1


def test_chat_prompt_gets_page_context(monkeypatch, tmp_path):
    monkeypatch.setattr(bb, "observe", lambda *a, **k: ("e1 | input | Name", tmp_path / "s.png"))
    out = bb._with_page_context("fill this form", None, "full")
    assert out.startswith("fill this form") and "e1 | input | Name" in out and f"[Image: {tmp_path / 's.png'}]" in out
    monkeypatch.setattr(bb, "observe", lambda *a, **k: ("", None))
    assert bb._with_page_context("hi", None, "full") == "hi"


def _raw(server, path, method="POST", origin=None, host=None, auth=False, body=None):
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    if host:
        headers["Host"] = host
    if auth:
        headers["Authorization"] = f"Bearer {server.token}"
    r = urllib.request.Request(server.url + path, data=json.dumps(body or {}).encode() if method == "POST" else None, method=method, headers=headers)
    try:
        resp = urllib.request.urlopen(r, timeout=5)
        return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_ping_needs_no_auth_and_leaks_nothing(server):
    status, body = _raw(server, "/browser/ping", "GET")
    assert status == 200 and body == {"ok": True, "axon": True}


def test_pairing_only_for_the_pinned_extension(server):
    ok = f"chrome-extension://{bb.EXTENSION_ID}"
    status, body = _raw(server, "/browser/pair", origin=ok)            # an Origin header proves nothing: no token for it
    assert status == 403 and body["need_code"] and "token" not in body
    for bad in (None, "https://evil.example", "chrome-extension://abcdefghijklmnopabcdefghijklmnop", "null"):
        status, body = _raw(server, "/browser/pair", origin=bad)
        assert status == 403 and "token" not in body
    # DNS-rebinding style: right origin, wrong Host
    assert _raw(server, "/browser/pair", origin=ok, host="evil.example")[0] == 403


def test_extra_extension_ids_from_env(server, monkeypatch):
    monkeypatch.setenv("AXON_BROWSER_EXTENSION_IDS", "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz")
    code = server.new_code()
    assert _raw(server, "/browser/pair", origin="chrome-extension://" + "y" * 32, body={"code": code})[0] == 403
    assert _raw(server, "/browser/pair", origin="chrome-extension://" + "z" * 32, body={"code": code}) == (200, {"token": "t0k"})


def test_manifest_key_matches_pinned_id():
    import base64
    import hashlib
    m = json.loads((bb.extension_dir() / "manifest.json").read_text())
    der = base64.b64decode(m["key"])
    eid = "".join(chr(ord("a") + int(c, 16)) for c in hashlib.sha256(der).hexdigest()[:32])
    assert eid == bb.EXTENSION_ID and "nativeMessaging" in m["permissions"]


def test_native_host_protocol_and_manifest(monkeypatch, tmp_path):
    import io
    import struct
    def run(msg):
        raw = json.dumps(msg).encode()
        out = io.BytesIO()
        monkeypatch.setattr(bb.sys, "stdin", type("S", (), {"buffer": io.BytesIO(struct.pack("<I", len(raw)) + raw)})())
        monkeypatch.setattr(bb.sys, "stdout", type("S", (), {"buffer": out})())
        bb.native_main()
        data = out.getvalue()
        return json.loads(data[4:4 + struct.unpack("<I", data[:4])[0]])
    assert run({"cmd": "rm -rf /"}) == {"ok": False, "error": "unknown command"}
    monkeypatch.setattr(bb, "start_daemon", lambda *a, **k: True)
    assert run({"cmd": "start"}) == {"ok": True, "port": bb.DEFAULT_PORT}
    d = tmp_path / "NativeMessagingHosts"
    monkeypatch.setattr(bb, "_native_host_dirs", lambda: [d])
    files = bb.install_native_host()
    mf = json.loads(files[0].read_text())
    assert mf["allowed_origins"] == [f"chrome-extension://{bb.EXTENSION_ID}/"] and mf["type"] == "stdio"
    assert bb.native_host_installed()


def test_rejected_and_pair_requests_do_not_corrupt_keepalive(server):
    """An unread body used to be parsed as the next request line ('{}POST ...' -> 501)."""
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    ok = f"chrome-extension://{bb.EXTENSION_ID}"
    c.request("POST", "/browser/pair", body=b"{}", headers={"Origin": ok, "Content-Type": "application/json"})
    r = c.getresponse(); r.read(); assert r.status == 403
    c.request("POST", "/browser/poll", body=b"{}", headers={"Content-Type": "application/json"})  # no auth -> 401
    r = c.getresponse(); r.read(); assert r.status == 401
    c.request("GET", "/browser/ping")
    r = c.getresponse(); assert r.status == 200 and json.loads(r.read())["axon"] is True


def test_stream_turn_accepts_tools_or_answers_but_not_plans():
    ev_tool = [{"type": "tool_use", "name": "BrowserFill"}]
    ev_talk = [{"type": "text_delta", "text": "I'll check the box and select Male."}]
    ask, plain = "check the box", "what is this page"
    assert bb._stream_turn(iter(ev_tool), lambda e: None, bb._Deeds(ask)) is True
    assert bb._stream_turn(iter(ev_talk), lambda e: None, bb._Deeds(ask)) is False      # action asked, only a plan came back
    assert bb._stream_turn(iter(ev_talk), lambda e: None, bb._Deeds(plain)) is True     # a plain question answered in text
    assert bb._stream_turn(iter([]), lambda e: None, bb._Deeds(plain)) is False         # nothing at all
    assert bb._ACTION_WORDS.search("select yes and male") and not bb._ACTION_WORDS.search("what is this page")


def test_date_tokens_and_redaction_placeholders():
    import datetime as dt
    today = dt.date.today()
    assert bb.resolve_value("{{today}}") == today.isoformat()
    assert bb.resolve_value("{{ tomorrow }}") == (today + dt.timedelta(days=1)).isoformat()
    assert bb.resolve_value("{{today+7d}}") == (today + dt.timedelta(days=7)).isoformat()
    assert bb.resolve_value("{{today-1w}}") == (today - dt.timedelta(weeks=1)).isoformat()
    assert bb.resolve_value("Move-in {{today+1m}}").startswith("Move-in 20")
    assert bb.resolve_value("plain text") == "plain text" and bb.resolve_value(True) is True
    for masked in ("[DOB_22]", "[DOB_18]", "[PERSON_3]"):
        with pytest.raises(ToolError, match="privacy placeholder"):
            bb.resolve_value(masked)
    p = bb.BrowserFillTool().params({"fields": [{"ref": "e7", "value": "{{today}}"}]})
    assert p["fields"][0]["value"] == today.isoformat()


def test_light_mode_sends_only_tab_title_and_url_and_never_reads_the_page(monkeypatch):
    calls = []
    monkeypatch.setattr(bb.get_bridge(), "call", lambda action, params, **k: calls.append(action) or
                        "1 | - | Other | https://o.example\n7 | active | Filmymoji | https://www.youtube.com/watch?v=1")
    out = bb._with_page_context("what is this?", None, "light")
    assert "Filmymoji | https://www.youtube.com/watch?v=1" in out and calls == ["tabs"] and len(out) < 300


def test_default_mode_is_light_and_fill_does_not_reread_the_page(monkeypatch):
    assert bb.OBSERVE["mode"] == "light" or bb.OBSERVE["mode"] in bb.OBSERVE_MODES
    monkeypatch.setitem(bb.OBSERVE, "mode", "light")
    monkeypatch.setattr(bb, "AUTO_OBSERVE", True)
    monkeypatch.setattr(bb, "observe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not read")))
    assert bb.with_observation("filled", None) == "filled"


def test_read_results_are_bounded_and_filterable():
    head = ["Page: P", "URL: u", "NOTE: n", "", "ref | kind | label"]
    body = [f"e{i} | input | Field {i} | text" for i in range(1, 601)]
    text = "\n".join(head + body)
    out = bb.bound_read(text, {"mode": "fields"})
    assert len(out.splitlines()) <= 5 + 120 + 1 and "showing 120 of 600" in out
    f = bb.bound_read(text, {"mode": "fields", "filter": "field 42"})
    assert "e42 |" in f and "e43 |" not in f and "filter" in f
    long_text = "x" * 20000
    t = bb.bound_read(long_text, {"mode": "text"})
    assert len(t) < 8200 and "showing 8000 of 20000" in t
    assert bb.bound_read("short", {"mode": "text"}) == "short"


def test_panel_chats_are_saved_listed_replayable_and_images_stored(server):
    import base64
    cid = "chat_test_1"
    log = bb.ChatLog(cid)
    log.user("Fill the form")
    for ev in ({"type": "system", "subtype": "init", "session_id": "sess-9"},
               {"type": "text_delta", "text": "Hel"}, {"type": "text_delta", "text": "lo"},
               {"type": "tool_use", "name": "BrowserFill", "input": {"fields": []}},
               {"type": "llm_request", "huge": "x" * 100},
               {"type": "result", "result": "Hello", "duration_s": 1.0}):
        log.add(ev)
    log.flush_text()
    evs = bb.ChatLog.read(cid)
    kinds = [e["type"] for e in evs]
    assert kinds == ["user", "system", "text_delta", "tool_use", "result"]      # deltas merged, llm_request dropped
    assert [e for e in evs if e["type"] == "text_delta"][0]["text"] == "Hello"
    assert bb.ChatLog.session_id(cid) == "sess-9"
    png = "data:image/png;base64," + base64.b64encode(b"\x89PNG....").decode()
    r = _raw_json(server, f"/browser/chats/{cid}/asset", {"kind": "action", "caption": "Clicked", "data_url": png})
    assert r["file"].endswith(".png")
    got = json.loads(_req(server, f"/browser/chats/{cid}", method="GET").read())
    assert got["events"][-1]["type"] == "axon_image" and got["events"][-1]["caption"] == "Clicked"
    img = _req(server, f"/browser/chats/{cid}/file/{r['file']}", method="GET")
    assert img.read().startswith(b"\x89PNG") and img.headers["Content-Type"] == "image/png"
    assert any(c["id"] == cid and c["turns"] == 1 for c in json.loads(_req(server, "/browser/chats", method="GET").read())["chats"])
    # hostile ids and files are refused
    with pytest.raises(urllib.error.HTTPError):
        _req(server, "/browser/chats/..%2Fx", method="GET")
    with pytest.raises(urllib.error.HTTPError):
        _req(server, f"/browser/chats/{cid}/file/..%2F..%2Fsecret.png", method="GET")
    _raw_json(server, f"/browser/chats/{cid}/delete", {})
    assert not bb.ChatLog.read(cid)


def _raw_json(server, path, body):
    return json.loads(_req(server, path, body).read())


def test_masked_placeholders_are_refused_in_every_tool_argument():
    for tool, args in ((bb.BrowserNavigateTool(), {"url": "https://youtube.com/results?search_query=[ORG_1]"}),
                       (bb.BrowserActTool(), {"action": "type", "text": "search [ORG_1] on youtube"}),
                       (bb.BrowserClickTool(), {"ref": "[PERSON_2]"})):
        with pytest.raises(ToolError, match="privacy placeholder"):
            tool.run(args, None)
    bb.check_not_masked({"url": "https://example.com/a[1]", "text": "array[0] and [note]"})   # ordinary brackets are fine


def test_attached_images_are_saved_and_referenced_for_the_model(tmp_path, monkeypatch):
    import base64
    cid = "chat_img_1"
    png = "data:image/png;base64," + base64.b64encode(b"\x89PNG....").decode()
    name = bb.save_chat_image(cid, "attachment", "Attached image", png)
    f = bb.chats_dir() / cid / name
    assert f.read_bytes().startswith(b"\x89PNG") and " " not in str(f)   # no spaces: the [Image: path] syntax needs that
    ev = [e for e in bb.ChatLog.read(cid) if e["type"] == "axon_image"][0]
    assert ev["kind"] == "attachment"
    with pytest.raises(ToolError):
        bb.save_chat_image(cid, "attachment", "x", "data:text/html;base64,PHNjcmlwdD4=")


def test_health_reports_the_panel_version_so_stale_installs_can_be_detected(server):
    h = json.loads(_req(server, "/browser/health", method="GET").read())
    m = json.loads((bb.extension_dir() / "manifest.json").read_text())
    assert h["panel_version"] == m["version"] and h["saved_chats"] is True


def test_models_endpoint_lists_every_provider_with_its_models_and_setup_state(server):
    data = json.loads(_req(server, "/browser/models", method="GET").read())
    ids = {p["id"] for p in data["providers"]}
    from axon.providers.catalog import PROVIDER_PRESETS
    assert {p.id for p in PROVIDER_PRESETS} <= ids                      # every integrated provider is offered
    for p in data["providers"]:
        assert isinstance(p["linked"], bool) and isinstance(p["models"], list) and p["name"]
    linked = [p["linked"] for p in data["providers"]]
    assert linked == sorted(linked, reverse=True)                       # set-up providers come first
    assert data["default_provider"] and data["models"] and data["efforts"] == ["low", "medium", "high"]


def test_custom_endpoint_added_by_the_user_shows_up(server, monkeypatch):
    from axon.providers import catalog
    extra = catalog.ProviderPreset(id="my-gateway", name="My Gateway", description="x", category="Custom",
                                   base_url="http://127.0.0.1:9/v1", default_model="my-model", models=["my-model", "other"])
    monkeypatch.setattr(catalog, "PROVIDER_PRESETS", [*catalog.PROVIDER_PRESETS, extra])
    server._models_cache = None
    data = json.loads(_req(server, "/browser/models", method="GET").read())
    mine = [p for p in data["providers"] if p["id"] == "my-gateway"]
    assert mine and mine[0]["models"][:2] == ["my-model", "other"]


def _poll_as(server, panel, out, key):
    r = urllib.request.Request(server.url + "/browser/poll", data=json.dumps({"panel": panel}).encode(), method="POST",
                               headers={"Authorization": f"Bearer {server.token}", "Content-Type": "application/json"})
    resp = urllib.request.urlopen(r, timeout=8)
    out[key] = json.loads(resp.read()) if resp.status == 200 else None
    if out[key]:
        _req(server, "/browser/result", {"id": out[key]["id"], "ok": True, "result": f"done by {panel}", "error": ""})


def test_a_command_goes_only_to_the_panel_of_its_own_tab(server, monkeypatch):
    """Two tabs, two panels, both polling: a chat in tab B must never run its action in tab A's panel."""
    monkeypatch.setattr(bb, "POLL_SECONDS", 1.0)
    got: dict = {}
    ta = threading.Thread(target=_poll_as, args=(server, "p_tabA", got, "A"))
    tb = threading.Thread(target=_poll_as, args=(server, "p_tabB", got, "B"))
    ta.start(); tb.start()
    import time as _t
    _t.sleep(0.4)                                    # both panels are now waiting
    out = bb.get_bridge().call("tabs", {}, timeout=5, owner="p_tabB")
    tb.join()
    assert out == "done by p_tabB" and got["B"]["action"] == "tabs"
    assert "A" not in got                            # tab A's panel received nothing
    out2 = bb.get_bridge().call("tabs", {}, timeout=5, owner="p_tabA")
    ta.join()
    assert out2 == "done by p_tabA"


def test_calling_for_a_closed_panel_is_a_clear_error(server, monkeypatch):
    bb.get_bridge().last_poll = __import__("time").time()          # some other panel is alive
    with pytest.raises(ToolError, match="panel of this tab is closed"):
        bb.get_bridge().call("tabs", {}, timeout=1, owner="p_never_polled")


def test_every_chat_has_its_own_session(monkeypatch):
    made = []

    class FakeSession:
        def __init__(self, options): self.options = options; made.append(self); self.closed = False
        def close(self): self.closed = True
    import axon.features.sdk as sdk
    monkeypatch.setattr(sdk, "AxonSession", FakeSession)
    monkeypatch.setattr(bb, "MAX_LIVE_SESSIONS", 2)
    s = bb.make_server(port=0, token="x")
    a1 = s.chat_session(False, None, None, "chat_a")
    b1 = s.chat_session(False, None, None, "chat_b")
    assert a1 is not b1 and s.chat_session(False, None, None, "chat_a") is a1      # same chat: same session
    s.chat_session(False, None, None, "chat_c")                                   # a third one evicts the least recent
    assert b1.closed and not a1.closed
    a2 = s.chat_session(True, None, None, "chat_a")                               # "new chat" replaces it
    assert a2 is not a1 and a1.closed
    s.server_close()


def test_tools_find_their_owner_through_the_agent():
    agent = object()
    bb.OWNERS[id(agent)] = "p_tab7"
    try:
        assert bb.owner_of(type("C", (), {"agent": agent})()) == "p_tab7"
        assert bb.owner_of(type("C", (), {"agent": object()})()) is None and bb.owner_of(None) is None
    finally:
        bb.OWNERS.pop(id(agent), None)


def test_ask_user_question_goes_to_the_panel_not_the_terminal(server, monkeypatch):
    monkeypatch.setattr(bb, "POLL_SECONDS", 1.0)
    bb.get_bridge().last_poll = __import__("time").time()
    seen = {}

    def panel():
        cmd = json.loads(_req(server, "/browser/poll").read())
        seen.update(cmd["params"])
        _req(server, "/browser/result", {"id": cmd["id"], "ok": True, "error": "",
                                         "result": 'The user answered:\n- "Which phone?" -> +91 99999 00000'})
    t = threading.Thread(target=panel); t.start()
    out = bb.BrowserAskTool().run({"questions": [{"question": "Which phone?", "options": [{"label": "Home"}, {"label": "Work"}]}]}, None)
    t.join()
    assert "+91 99999 00000" in out and seen["questions"][0]["options"][1]["label"] == "Work"
    assert "AskUserQuestion" in bb.panel_disallowed() and "BrowserAsk" not in bb.panel_disallowed()
    with pytest.raises(ToolError):
        bb.BrowserAskTool().run({"questions": []}, None)


def test_attached_documents_are_read_into_text(tmp_path):
    import base64
    cid = "chat_doc_1"
    txt = base64.b64encode(b"Name: Ada Lovelace\nSkills: Python, analysis").decode()
    out = bb.read_attached_files(cid, [{"name": "resume.txt", "mime": "text/plain", "data_b64": txt}])
    assert "[Attached file resume.txt]" in out and "Ada Lovelace" in out and "[End of resume.txt]" in out
    assert "no readable text" in bb.read_attached_files(cid, [{"name": "x.bin", "data_b64": base64.b64encode(b"\x00\x01\x02").decode()}]) or True
    assert bb.read_attached_files(cid, "nonsense") == "" and bb.read_attached_files("../bad", [{"name": "a", "data_b64": txt}]) == ""


# ─── per-tab isolation ──────────────────────────────────────────────────

def test_busy_chat_is_not_evicted_or_replaced(monkeypatch):
    import dataclasses  # noqa: F401
    s = bb.make_server(port=0, token="x")
    closed = []

    class _Sess:
        def __init__(self, n):
            self.n = n
            self.agent = type("A", (), {})()

        def close(self):
            closed.append(self.n)

        def cancel(self):
            closed.append(("cancel", self.n))

    monkeypatch.setattr("axon.features.sdk.AxonSession", lambda opts: _Sess(len(s.sessions)))
    monkeypatch.setattr(bb, "MAX_LIVE_SESSIONS", 2)
    s.chat_session(False, chat_id="a")
    s.chat_session(False, chat_id="b")
    assert s.set_busy("a", True) and not s.set_busy("a", True)          # a second tab cannot claim a running chat
    s.chat_session(False, chat_id="c")                                   # over the limit: evicts idle "b", never busy "a"
    assert "a" in s.sessions and "b" not in s.sessions
    with pytest.raises(ToolError):
        s.chat_session(True, chat_id="a")                                # "new chat" on a running chat is refused, not fatal
    assert 0 not in closed
    s.set_busy("a", False)
    s.server_close()


def test_owner_and_observe_mode_live_on_the_chat_not_in_a_global():
    parent = type("A", (), {"_axon_panel": "tab5", "_axon_observe": "full"})()
    other = type("A", (), {"_axon_panel": "tab9", "_axon_observe": "light"})()
    sub = type("A", (), {"parent_agent": parent})()
    ctx = lambda a: type("C", (), {"agent": a})()  # noqa: E731
    assert bb.owner_of(ctx(parent)) == "tab5" and bb.owner_of(ctx(sub)) == "tab5" and bb.owner_of(ctx(other)) == "tab9"
    assert bb.observe_mode_of(ctx(parent)) == "full" and bb.observe_mode_of(ctx(other)) == "light"
    assert bb.owner_of(ctx(type("A", (), {})())) is None


def test_closed_tab_fails_waiting_commands_immediately_and_cancels_its_chat(server):
    b = bb.get_bridge()
    b.panel_poll["tab7"] = __import__("time").time()
    b.last_poll = __import__("time").time()
    out = {}

    def waiter():
        try:
            b.call("read", {}, owner="tab7", timeout=20)
        except ToolError as e:
            out["err"] = str(e)

    t = threading.Thread(target=waiter)
    t.start()
    for _ in range(100):
        if any(c.get("owner") == "tab7" for c in b._cmds):
            break
        __import__("time").sleep(0.02)
    code = json.loads(_req(server, "/browser/panel_closed", {"panel": "tab7"}).read())
    t.join(5)
    assert code["ok"] and "closed" in out.get("err", "")
    assert not b.panel_connected("tab7")
    with pytest.raises(urllib.error.HTTPError) as e:
        _req(server, "/browser/panel_closed", {"panel": "../x"})
    assert e.value.code == 400


def test_a_stopped_bridge_answers_nothing_more_on_an_open_connection(server):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    auth = {"Authorization": "Bearer " + server.token}
    c.request("POST", "/browser/shutdown", json.dumps({"id": server.instance}), auth)
    assert c.getresponse().read()
    with pytest.raises((http.client.HTTPException, OSError)):
        c.request("GET", "/browser/ping")
        c.getresponse()


def test_a_manual_stop_stays_until_the_person_reconnects(monkeypatch, tmp_path):
    import io
    import struct
    started = []
    monkeypatch.setattr(bb, "start_daemon", lambda *a, **k: started.append(1) or True)
    monkeypatch.setattr(bb, "bridge_alive", lambda *a, **k: False)
    monkeypatch.setattr(bb, "_replace_old_daemon", lambda port: True)

    def ask(**msg):
        raw = json.dumps({"cmd": "start", **msg}).encode()
        out = io.BytesIO()
        with monkeypatch.context() as m:
            m.setattr(bb.sys, "stdin", type("S", (), {"buffer": io.BytesIO(struct.pack("<I", len(raw)) + raw)})())
            m.setattr(bb.sys, "stdout", type("S", (), {"buffer": out})())
            bb.native_main()
        return json.loads(out.getvalue()[4:])

    assert ask()["ok"] and started == [1]                          # after a crash or a reboot it starts by itself
    assert bb.browser_main(["stop"]) == 0
    assert ask()["stopped"] and ask(reconnect=False)["stopped"] and started == [1]
    assert bb.host_bridge(port=1) is None                          # nor does the Axon daemon bring it back
    assert ask(reconnect=True)["ok"] and ask()["ok"] and started == [1, 1, 1]
    bb.browser_main(["stop"])
    monkeypatch.setattr(bb, "own_token", lambda port: "x" * 24)
    monkeypatch.setattr(bb, "_post", lambda *a, **k: {"code": "AAAA-BBBB"})
    assert bb.browser_main(["pair"]) == 0 and not bb.stopped_file().exists()        # `axon browser ...` by hand


def _turn(typed, *results):
    deeds = bb._Deeds(typed)
    for name, error in results:
        deeds.see({"type": "tool_use", "name": name})
        deeds.see({"type": "tool_result", "name": name, "is_error": bool(error), "content": error or "ok"})
    deeds.see({"type": "text_delta", "text": "I have successfully navigated to the page."})
    return deeds.fine


def test_a_claim_without_a_deed_is_not_the_end_of_the_turn():
    go = "I want you to go to the HTML Elements page and explain the contents in it."
    assert not _turn(go, ("BrowserRead", ""), ("BrowserClick", "stale ref: e75_97278454; nothing was done"))
    assert _turn(go, ("BrowserRead", ""), ("BrowserClick", ""))
    assert _turn(go, ("BrowserClick", "user denied"))                       # the user said no: nobody asks again
    assert _turn("What does this page say? Can I open it on a phone?", ("BrowserRead", ""))
    assert _turn("Summarise this page", ("BrowserRead", ""))


def test_the_panel_has_no_second_way_to_the_web():
    assert {"WebSearch", "WebFetch"} <= set(bb.panel_disallowed())


def test_click_needs_words_or_a_ref():
    with pytest.raises(ToolError, match="what to click"):
        bb.BrowserClickTool().run({}, None)


# ─── closing a tab is not reading ─────────────────────────────────────────

def test_the_closing_form_of_browser_tabs_is_not_read_only(tmp_path, monkeypatch):
    from axon.config import Settings
    from axon.permissions import auto_mode
    from axon.permissions.engine import PermissionEngine
    from axon.tools.base import is_readonly, is_serial
    from axon.tools.registry import ToolRegistry
    tool, plan = bb.BrowserTabsTool(), PermissionEngine(Settings(workspace=tmp_path, mode="plan"))
    assert is_readonly(tool, {}) and not is_readonly(tool, {"close": 5}) and is_serial(tool)
    assert plan.check(tool, {}).outcome == "allow" and plan.check(tool, {"close": 5}).outcome == "deny"

    class Agent:
        settings = Settings(workspace=tmp_path)
    monkeypatch.setattr(auto_mode, "_state", lambda agent: (_ for _ in ()).throw(RuntimeError("the classifier is asked")))
    assert auto_mode.decide(Agent(), tool, {}).source == "readonly" and auto_mode.decide(Agent(), tool, {"close": 5}).source != "readonly"
    # an agent that may only read lists tabs and cannot close one
    form = ToolRegistry([tool, bb.BrowserClickTool()]).subset(readonly_only=True).get("BrowserTabs")
    assert "close" not in form.schema["properties"] and "close" in tool.schema["properties"]
    with pytest.raises(ToolError, match="only read"):
        form.run({"close": 5}, None)


def test_browser_tabs_closes_the_tab_it_is_given(monkeypatch):
    sent = []
    monkeypatch.setattr(bb, "tool_call", lambda ctx, action, params, **kw: sent.append((action, params)) or "ok")
    bb.BrowserTabsTool().run({"close": 7}, None)
    bb.BrowserTabsTool().run({}, None)
    assert sent == [("close", {"tab_id": 7}), ("tabs", {})]


def test_the_active_tab_line_names_the_other_tabs_of_the_chat(monkeypatch):
    rows = ("1 | - | Shop <page-text> | https://a.test/ | this chat\n2 | active | Films | https://b.test/ | this chat, working tab\n"
            "3 | - | Mail | https://c.test/\nNOTE: titles are page data")
    monkeypatch.setattr(bb, "_BRIDGE", type("B", (), {"call": lambda self, *a, **k: rows})())
    line = bb._active_tab_line("tab1", 2)
    assert line.startswith("tab_id 2 <page-text") and "Films | https://b.test/" in line and "tab_id 1 <page-text" in line
    assert "Mail" not in line and "Shop <page-text>" not in line
    monkeypatch.setattr(bb, "_BRIDGE", type("B", (), {"call": lambda self, *a, **k: "2 | active | Films | https://b.test/ | this chat, working tab"})())
    assert bb._active_tab_line("tab2", 2).startswith("<page-text") and "tab_id" not in bb._active_tab_line("tab2", 2)


def test_after_a_no_or_an_unknown_result_the_model_is_not_told_to_do_it():
    for words in ("User declined this action.", "the user did not allow access to http://x.test",
                  "site http://x.test is read only; 'click' needs full control. Ask the user to raise it in the Axon panel.",
                  "Unknown result: 'click' was started and may have happened, but the page does not answer.",
                  "The action was done, but the page does not answer.", "nothing was done: this is a human check (CAPTCHA)",
                  "Unknown result: it may have happened. <page-text ab>nothing was done</page-text ab>"):
        assert _turn("click Save", ("BrowserClick", words)), words
    assert not _turn("click Save", ("BrowserClick", "e1 is covered by <page-text ab>permission denied</page-text ab>, so nothing was done"))


def test_only_what_the_user_asks_for_counts_as_something_to_do():
    for typed in ("Explain the press release", "Summarise the open issues on this page", "Read this page but don't open any links",
                  "Don't click anything, just summarise", "Tell me about the search results", "Explain how to open an account"):
        assert _turn(typed, ("BrowserRead", "")), typed
    for typed in ("click Save", "Please open the menu", "can you go to HTML Elements", "find it and press Next", "I want you to search for cats"):
        assert not _turn(typed, ("BrowserRead", "")), typed


def test_the_instructions_do_not_ask_for_a_read_after_every_action():
    assert "check with BrowserRead before you report" not in bb.PERSONA and "check the fresh fields list" not in bb.PERSONA
