"""What the person sets up in the Chrome panel: keys, own providers, usage, memory, saved details, settings, compact."""
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from axon import storage
from axon.features import browser_bridge as bb
from axon.features import dash_providers as dp
from axon.providers import endpoints as ep

KEY = "sk-test-0123456789abcdefghij"


@pytest.fixture(autouse=True)
def _alone(monkeypatch):
    monkeypatch.setattr(bb, "_vault", lambda: None)
    monkeypatch.setattr(bb, "_BRIDGE", bb.Bridge())
    monkeypatch.setattr(bb, "AUTO_OBSERVE", False)
    for var in ("GROQ_API_KEY", "MY_LAB_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    yield
    bb.TOOLS.clear()
    for var in ("GROQ_API_KEY", "MY_LAB_API_KEY"):
        os.environ.pop(var, None)


@pytest.fixture
def server(tmp_path):
    s = bb.make_server(port=0, token="t0k", defaults=bb.panel_defaults(tmp_path))
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def ask(server, path, body=None, token="t0k"):
    r = urllib.request.Request(server.url + path, data=None if body is None else json.dumps(body).encode(),
                               method="GET" if body is None else "POST", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def provider(server, pid):
    _, data = ask(server, "/browser/models?refresh=1")
    return next((p for p in data["providers"] if p["id"] == pid), None)


def test_every_route_needs_the_token(server):
    from axon.features import browser_options as bo
    for name in bo.GET:
        assert ask(server, f"/browser/options/{name}", token="other")[0] == 401
    for name in bo.POST:
        assert ask(server, f"/browser/options/{name}", {}, token="other")[0] == 401
    assert ask(server, "/browser/options/nothing")[0] == 404 and ask(server, "/browser/options/nothing", {})[0] == 404


def test_a_key_is_tried_first_then_saved_and_never_sent_back(server, monkeypatch):
    tried = []
    monkeypatch.setattr(dp, "test_key", lambda pid, key, url, model: (tried.append((pid, key)), {"ok": len(tried) > 1, "message": "The provider refused it."})[1])
    assert provider(server, "groq")["key_set"] is False
    code, out = ask(server, "/browser/options/key", {"provider": "groq", "key": KEY})
    assert code == 200 and out == {"ok": False, "message": "The provider refused it.", "can_save": True}
    assert provider(server, "groq")["key_set"] is False                    # refused: nothing was written
    rev = server.library_rev
    code, out = ask(server, "/browser/options/key", {"provider": "groq", "key": KEY})
    assert code == 200 and out["ok"] and tried == [("groq", KEY)] * 2
    assert server.library_rev > rev                                       # open chats use it from their next message
    row = provider(server, "groq")
    assert row["key_set"] and row["linked"] and row["key_from"]
    assert KEY not in json.dumps(ask(server, "/browser/models?refresh=1")[1]) and KEY not in json.dumps(out)
    code, out = ask(server, "/browser/options/key/remove", {"provider": "groq"})
    assert out["ok"] and provider(server, "groq")["key_set"] is False and "GROQ_API_KEY" not in os.environ


def test_a_key_that_axon_does_not_keep_cannot_be_removed_here(server, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    code, out = ask(server, "/browser/options/key/remove", {"provider": "groq"})
    assert code == 200 and out["ok"] is False and "environment" in out["message"] and KEY not in out["message"]


def test_wrong_input_for_a_key_is_refused(server):
    assert ask(server, "/browser/options/key", {"provider": "groq", "key": ""})[0] == 400
    assert ask(server, "/browser/options/key", {"provider": "groq", "key": ["x"]})[0] == 400
    assert ask(server, "/browser/options/key", {"provider": "no-such", "key": KEY})[0] == 404


def test_an_own_provider_is_added_with_its_models_and_removed_again(server, monkeypatch):
    seen = []
    monkeypatch.setattr(ep, "fetch_models", lambda url, key="", form="openai", timeout=8.0: (seen.append((url, key, form)), ep.RemoteModels(["lab-1", "lab-2"]))[1])
    code, out = ask(server, "/browser/options/endpoint", {"name": "My Lab", "url": "https://llm.example.com/v1/", "key": KEY})
    assert code == 200 and out["ok"] and out["id"] == "my-lab" and out["model"] == "lab-1" and KEY not in json.dumps(out)
    assert seen[0] == ("https://llm.example.com/v1", KEY, "openai")
    row = provider(server, "my-lab")
    assert row["custom"] and row["key_set"] and row["default_model"] == "lab-1"
    assert ask(server, "/browser/options/endpoint/remove", {"provider": "groq"})[0] == 400       # a built-in one stays
    code, out = ask(server, "/browser/options/endpoint/remove", {"provider": "my-lab"})
    assert out["ok"] and provider(server, "my-lab") is None


def test_an_own_provider_that_does_not_answer_is_only_saved_when_asked(server, monkeypatch):
    monkeypatch.setattr(ep, "fetch_models", lambda *a, **k: ep.RemoteModels([], "cannot reach it; try later"))
    body = {"name": "My Lab", "url": "https://llm.example.com/v1", "model": "lab-1"}
    code, out = ask(server, "/browser/options/endpoint", body)
    assert code == 200 and out["ok"] is False and out["can_save"] and provider(server, "my-lab") is None
    assert ask(server, "/browser/options/endpoint", {**body, "anyway": True})[1]["ok"] and provider(server, "my-lab")
    assert ask(server, "/browser/options/endpoint", {"url": "ftp://x"})[0] == 400
    assert ask(server, "/browser/options/endpoint", {"name": "groq", "url": "https://llm.example.com/v1"})[0] == 400


def test_your_own_address_is_a_choice_and_the_first_one(server, monkeypatch):
    """An address saved by the web page or in config.toml has no name: the panel offers it and starts with it."""
    from axon.providers import catalog
    monkeypatch.setattr(catalog, "fetch_provider_models", lambda preset, key="", base=None, timeout=3.0: (["corp-1", "corp-2"], 200))
    storage.user_file("config.toml").parent.mkdir(parents=True, exist_ok=True)
    storage.user_file("config.toml").write_text('base_url = "https://llm.corp.example/v1"\nmodel = "corp-1"\napi_key = "corp-key-0123456789"\n')
    _, data = ask(server, "/browser/models?refresh=1")
    row = next(p for p in data["providers"] if p["id"] == "custom")
    assert data["default_provider"] == "custom" and row["linked"] and row["models"] == ["corp-1", "corp-2"] and row["default_model"] == "corp-1"
    assert "https://llm.corp.example/v1" in row["about"] and not row["custom"] and "corp-key" not in json.dumps(data)
    now = server.chat_session(True, "corp-2", None, "c1", "custom").agent.settings
    assert (now.base_url, now.model, now.api_key.get_secret_value()) == ("https://llm.corp.example/v1", "corp-2", "corp-key-0123456789")
    now = server.chat_session(True, "gpt-5", None, "c1", "openai").agent.settings            # another provider: its own address, no key of yours
    assert now.base_url == "https://api.openai.com/v1" and "corp-key" not in now.api_key.get_secret_value()


def _call(sid, model="m-1", cost=0.5):
    storage.record_usage(workspace=storage.axon_home(), session_id=sid, model=model, source="main", cost=cost,
                         usage={"input": 100, "output": 10, "cache_read": 50, "cache_write": 0})


def test_usage_of_this_chat_counts_its_subagents_and_no_other_chat(server):
    bb.ChatLog("c1").add({"type": "system", "subtype": "init", "session_id": "s-1"})
    _call("s-1")
    _call("s-1_sub_1", "m-2", 0.25)
    _call("s-9", cost=9)
    code, out = ask(server, "/browser/options/usage?period=today&chat_id=c1")
    assert code == 200 and out["chat"]["calls"] == 2 and out["chat"]["cost"] == 0.75
    assert [m["name"] for m in out["chat"]["models"]] == ["m-1", "m-2"]
    assert out["total"]["calls"] == 3 and out["total"]["cost"] == 9.75
    assert ask(server, "/browser/options/usage?period=all&chat_id=../x")[1]["chat"] is None
    assert ask(server, "/browser/options/usage?period=yesterday")[0] == 400


def test_memory_can_be_added_changed_and_removed(server):
    code, out = ask(server, "/browser/options/memory/save", {"scope": "global", "body": "Prefers short answers"})
    assert code == 200 and out["ok"]
    _, data = ask(server, "/browser/options/memory")
    row = next(m for m in data["memories"] if "short answers" in m["body"])
    assert data["auto"] in (True, False)
    assert ask(server, "/browser/options/memory/update", {"scope": row["scope"], "id": row["id"], "body": "Prefers long answers", "expected_sha": row["sha"]})[0] == 200
    assert ask(server, "/browser/options/memory/update", {"scope": row["scope"], "id": row["id"], "body": "x", "expected_sha": row["sha"]})[0] == 409
    assert ask(server, "/browser/options/memory/delete", {"scope": row["scope"], "id": row["id"]})[1]["ok"]
    assert not [m for m in ask(server, "/browser/options/memory")[1]["memories"] if m["id"] == row["id"]]
    assert ask(server, "/browser/options/memory/auto", {"enabled": False})[1]["ok"]
    assert ask(server, "/browser/options/memory")[1]["auto"] is False


def test_saved_details_are_kept_without_secrets_and_with_real_files_only(server, tmp_path):
    cv = tmp_path / "cv.pdf"
    cv.write_text("x")
    code, out = ask(server, "/browser/options/details", {"set": {"email": "ada@example.com", "file:resume": str(cv)}})
    assert code == 200 and {d["key"]: d["value"] for d in out["details"]} == {"email": "ada@example.com", "file:resume": str(cv.resolve())}
    assert bb.load_profile()["email"] == "ada@example.com"
    for bad in ({"password": "x"}, {"card number": "4111"}, {"file:cv": "/no/such/file"}, {"": "x"}, {"a\nb": "x"}, {"phone": ""}):
        assert ask(server, "/browser/options/details", {"set": bad})[0] == 400
    assert [d["key"] for d in ask(server, "/browser/options/details", {"unset": ["email"]})[1]["details"]] == ["file:resume"]


def test_settings_that_matter_here_are_saved_for_the_next_message(server):
    rows = {r["key"]: r for r in ask(server, "/browser/options/settings")[1]["settings"]}
    assert "budget" in rows and "vim_mode" not in rows and "mode" not in rows
    rev = server.library_rev
    assert ask(server, "/browser/options/settings", {"key": "auto_effort", "value": not rows["auto_effort"]["value"]})[1]["ok"]
    assert ask(server, "/browser/options/settings", {"key": "budget", "value": 2.5})[1]["ok"] and server.library_rev >= rev + 2
    now = {r["key"]: r["value"] for r in ask(server, "/browser/options/settings")[1]["settings"]}
    assert now["auto_effort"] is not rows["auto_effort"]["value"] and now["budget"] == 2.5
    for bad in ({"key": "mode", "value": "bypass"}, {"key": "budget", "value": -1}, {"key": "budget", "value": True}, {"key": "output_style", "value": "no-such"}):
        assert ask(server, "/browser/options/settings", bad)[0] == 400


def test_compact_waits_for_a_chat_that_is_working(server):
    assert ask(server, "/browser/options/compact", {"chat_id": "c1"})[0] == 400          # nothing said yet
    bb.ChatLog("c1").add({"type": "system", "subtype": "init", "session_id": "s-1"})
    turn = server.begin_turn("c1", "")
    assert ask(server, "/browser/options/compact", {"chat_id": "c1"})[0] == 409
    server.end_turn(turn)
    assert ask(server, "/browser/options/context?chat_id=c1")[1] == {}


def test_an_unexpected_error_names_no_text(server, monkeypatch):
    def boom(*a):
        raise RuntimeError("the key is " + KEY)
    monkeypatch.setattr(dp, "test_key", boom)
    code, out = ask(server, "/browser/options/key", {"provider": "groq", "key": KEY})
    assert code == 500 and KEY not in json.dumps(out)
