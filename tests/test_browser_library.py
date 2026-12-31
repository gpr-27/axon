"""The side panel's connectors / skills / plugins sheet: catalog, install guards, on/off and remove."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from axon.features import browser_bridge as bb
from axon.features import browser_library as bl


@pytest.fixture
def server(tmp_path):
    s = bb.make_server(port=0, token="t0k", defaults=bb.panel_defaults(tmp_path))
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def _call(server, path, body=None, method="POST"):
    r = urllib.request.Request(server.url + path, data=json.dumps(body or {}).encode() if method == "POST" else None,
                               method=method, headers={"Authorization": "Bearer t0k", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_catalog_for_each_tab(server):
    for tab in bl.TABS:
        code, data = _call(server, f"/browser/library?tab={tab}", method="GET")
        assert code == 200 and data["tab"] == tab and data["entries"] and isinstance(data["mine"], list)
    _, data = _call(server, "/browser/library?tab=connectors", method="GET")
    gh = next(e for e in data["entries"] if e["id"] == "github")
    assert gh["needs"] and gh["needs"][0]["name"].isupper() and gh["installed"] is False


def test_search_narrows_the_list(server):
    _, everything = _call(server, "/browser/library?tab=connectors", method="GET")
    _, some = _call(server, "/browser/library?tab=connectors&q=github", method="GET")
    assert 0 < some["total"] < everything["total"]


def test_bad_input_is_refused_in_plain_words(server):
    assert _call(server, "/browser/library?tab=bogus", method="GET")[0] == 400
    code, data = _call(server, "/browser/library/install", {"tab": "connectors", "id": "../etc/passwd"})
    assert code == 400 and "error" in data
    code, _ = _call(server, "/browser/library/install", {"tab": "connectors", "id": "github", "env": {"lower": "x"}})
    assert code == 400
    code, _ = _call(server, "/browser/library/install", {"tab": "connectors", "id": "github", "env": {"A": "x\ny"}})
    assert code == 400


def test_install_without_the_needed_key_says_what_is_missing(server):
    code, data = _call(server, "/browser/library/install", {"tab": "connectors", "id": "github"})
    assert code == 200 and data["ok"] is False and "GITHUB_PERSONAL_ACCESS_TOKEN" in data["message"]
    assert "Error:" not in data["message"] and "--env" not in data["message"]


def test_a_connector_that_still_needs_a_sign_in_says_so_and_has_a_button(server, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "axon-home"))
    env = {"GOOGLE_MCP_CLIENT_ID": "1-a.apps.googleusercontent.com", "GOOGLE_MCP_CLIENT_SECRET": "s3cret"}
    _, data = _call(server, "/browser/library/install", {"tab": "connectors", "id": "google-workspace", "env": env})
    assert data["ok"] is True and "gmail" in data["installed"] and "s3cret" not in data["message"]
    assert data["message"].endswith("Sign-in needed, once for all of them.")
    _, data = _call(server, "/browser/library?tab=connectors", method="GET")
    assert next(m for m in data["mine"] if m["name"] == "gmail")["signed_out"] is True
    code, data = _call(server, "/browser/library/signin", {"tab": "connectors", "id": "nothere"})
    assert code == 200 and data["ok"] is False and data["message"]


def test_requires_the_token(server):
    r = urllib.request.Request(server.url + "/browser/library?tab=skills", headers={"Authorization": "Bearer nope"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(r, timeout=10)
    assert e.value.code == 401


def test_user_skill_can_be_switched_off_on_and_removed(server, tmp_path):
    from axon.marketplace.skill_tools import skills_root
    d = skills_root(tmp_path, "user") / "my-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: my-skill\ndescription: Does a thing\n---\nDo the thing.\n")
    _, data = _call(server, "/browser/library?tab=skills", method="GET")
    mine = {m["name"]: m for m in data["mine"]}
    assert mine["my-skill"]["enabled"] is True
    assert _call(server, "/browser/library/toggle", {"tab": "skills", "id": "my-skill", "enabled": False})[1]["ok"] is True
    _, data = _call(server, "/browser/library?tab=skills", method="GET")
    assert {m["name"]: m for m in data["mine"]}["my-skill"]["enabled"] is False
    assert _call(server, "/browser/library/toggle", {"tab": "skills", "id": "my-skill", "enabled": True})[1]["ok"] is True
    assert _call(server, "/browser/library/remove", {"tab": "skills", "id": "my-skill"})[1]["ok"] is True
    assert not d.exists()


def test_a_plugin_can_be_switched_off_and_on(server, tmp_path):
    from axon.commands import marketplace, plugins
    source = tmp_path / "source"
    (source / ".claude-plugin").mkdir(parents=True)
    (source / ".claude-plugin" / "plugin.json").write_text('{"name": "my-plugin", "version": "1.0.0"}')
    (source / "commands").mkdir()
    (source / "commands" / "hello.md").write_text("Say hello.")
    plugins.install_plugin(str(source), marketplace.install_root(tmp_path, "user"), workspace=tmp_path)

    def shown():
        return {m["name"]: m["enabled"] for m in _call(server, "/browser/library?tab=plugins", method="GET")[1]["mine"]}
    assert shown()["my-plugin"] is True
    for state in (False, True):
        assert _call(server, "/browser/library/toggle", {"tab": "plugins", "id": "my-plugin", "enabled": state})[1]["ok"] is True
        assert shown()["my-plugin"] is state
    assert _call(server, "/browser/library/toggle", {"tab": "plugins", "id": "nope", "enabled": False})[1]["ok"] is False


def test_panel_files_are_wired_in():
    from pathlib import Path
    ext = Path(bb.__file__).resolve().parents[1] / "browser_extension"
    html = (ext / "sidepanel.html").read_text()
    import re
    files = re.findall(r'(?:src|href)="([^"]+)"', html)
    assert "library.js" in files and "options.js" in files and "sheets.css" in files
    assert [f for f in files if not (ext / f).is_file()] == []
    assert "api(path, opts)" in (ext / "sidepanel.js").read_text()
