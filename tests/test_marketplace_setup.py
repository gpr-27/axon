"""AG15 and AG20: connectors that need setup first say so, take the OAuth client you made, and a secret typed for an
install that fails is not kept."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from axon.features import browser_library, dash_api
from axon.marketplace import browser, catalog, installer, suggest
from axon.marketplace.cli import Marketplace
from axon.marketplace.installer import HealthResult
from axon.mcp.config import MCPConfig, ServerSpec
from axon.mcp.oauth import OAuthManager, TokenStore, auth_store_path, endpoint_key
from axon.providers.keystore import set_env_value, user_env_path
from axon.ui import menus

GOOGLE = ("gmail", "google-calendar", "google-drive", "google-docs", "google-sheets", "google-slides", "google-tasks", "google-chat",
          "google-contacts")
NEEDS_SETUP = (*GOOGLE, "google-workspace", "slack", "figma", "aws-mcp")
CLIENT = ["--env", "GOOGLE_MCP_CLIENT_ID=id-1.apps.googleusercontent.com", "--env", "GOOGLE_MCP_CLIENT_SECRET=shh-1"]


def entry(connector_id: str) -> catalog.Connector:
    return catalog.find_entry(catalog.load_connectors(), connector_id)


def answers(status: str = "connected"):
    return lambda spec, ws, timeout: HealthResult(status, "boom", ["t"] if status == "connected" else [])


def shop(words: list[str], workspace: Path, status: str = "connected", **ask) -> tuple[int, str]:
    said: list[str] = []
    return Marketplace(workspace, out=said.append, health_check=answers(status), **ask).run(words).code, "\n".join(said)


def stored_client(connector_id: str) -> dict:
    return TokenStore().get(endpoint_key(ServerSpec.from_dict("x", {"type": "http", "url": entry(connector_id).url}))).get("client") or {}


@pytest.fixture(autouse=True)
def no_exported_keys(monkeypatch: pytest.MonkeyPatch):
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


# ── the data ────────────────────────────────────────────────────────────────

def test_the_connectors_that_need_setup_carry_a_setup_block() -> None:
    assert {c.id for c in catalog.load_connectors() if c.setup} == set(NEEDS_SETUP)
    for connector_id in NEEDS_SETUP:
        setup = entry(connector_id).setup
        assert setup.summary and setup.needs and setup.docs_url.startswith("https://") and setup.checked
        assert setup.usable is (connector_id != "figma") and bool(setup.steps) is setup.usable
    assert [v.name for v in entry("slack").env_vars] == ["SLACK_MCP_CLIENT_ID", "SLACK_MCP_CLIENT_SECRET"]
    assert not entry("aws-mcp").env_vars


def test_every_google_service_is_there_at_googles_own_address() -> None:
    hosts = {i: urlsplit(entry(i).url) for i in GOOGLE}
    assert all(u.scheme == "https" and u.hostname.endswith(".googleapis.com") and u.path == "/mcp/v1" for u in hosts.values())
    for connector_id in GOOGLE:
        scopes = entry(connector_id).setup.oauth["scopes"].split()
        assert scopes and all(s.startswith("https://www.googleapis.com/auth/") for s in scopes) and len(set(scopes)) == len(scopes)
    assert "hangouts-chat" in " ".join(entry("google-chat").setup.steps)           # sending needs a Chat app
    whole = entry("google-workspace")
    assert sorted(whole.includes) == sorted(GOOGLE) and not whole.url
    assert {tuple(v.name for v in entry(i).env_vars) for i in (*GOOGLE, whole.id)} == {("GOOGLE_MCP_CLIENT_ID", "GOOGLE_MCP_CLIENT_SECRET")}


@pytest.mark.parametrize("change, problem", [
    ({"steps": []}, "steps is empty"), ({"usable": False}, "reason"), ({"docs_url": "http://x.example"}, "https"),
    ({"checked": "soon"}, "date"), ({"oauth": {"token": "x"}}, "unknown setting"),
    ({"values": [{"name": "lower", "help": "x", "target": "client_id"}]}, "CAPITALS"),
    ({"values": [{"name": "A_SECRET", "help": "x", "target": "client_secret"}]}, "one client_id")])
def test_a_broken_setup_block_is_reported(change: dict, problem: str) -> None:
    good = {"summary": "s", "needs": ["n"], "steps": ["s"], "docs_url": "https://x.example", "checked": "2026-01-01", "usable": True}
    assert catalog.setup_problems(good) == []
    assert any(problem in p for p in catalog.setup_problems({**good, **change}))


# ── shown before install ────────────────────────────────────────────────────

def test_info_and_install_show_the_steps_first(workspace: Path) -> None:
    text = shop(["info", "gmail"], workspace)[1]
    for wanted in ("Set up first", "1. ", "GOOGLE_MCP_CLIENT_ID", "Guide: https://developers.google.com/"):
        assert wanted in text
    code, text = shop(["install", "gmail"], workspace)
    assert code == 1 and text.index("Set up first") < text.index("Installing") and "Missing required value(s)" in text
    assert "gmail" not in MCPConfig(workspace).load_specs()


def test_the_dashboard_and_the_chrome_panel_get_it_too(workspace: Path) -> None:
    row = next(r for r in dash_api.marketplace("connectors", "gmail", workspace)["entries"] if r["id"] == "gmail")
    assert "Google Cloud" in row["note"] and row["steps"][0].startswith("Open https://console.cloud.google.com/")
    assert not any("/mcp" in step or step.startswith("Install ") for step in row["steps"])       # the page has buttons for those
    rows = {r["id"]: r for r in browser_library.listing(workspace, "connectors")["entries"]}
    assert "api.slack.com" in rows["slack"]["steps"][0] and "Cannot be used from Axon yet" in rows["figma"]["note"]
    assert rows["slack"]["usable"] and not rows["figma"]["usable"]
    assert {"id": "google-calendar", "name": "Google Calendar"} in rows["google-workspace"]["includes"]
    assert [n["name"] for n in rows["slack"]["needs"]] == ["SLACK_MCP_CLIENT_ID", "SLACK_MCP_CLIENT_SECRET"]
    assert rows["context7"]["note"] == ""


def test_a_connector_axon_cannot_use_says_so_and_installs_nothing(workspace: Path) -> None:
    code, text = shop(["install", "figma", "--keep"], workspace)
    assert code == 1 and "cannot be used from Axon yet" in text and "waitlist" in text
    assert "figma" not in MCPConfig(workspace).load_specs()
    assert not suggest.can_install_unattended(entry("figma")) and not suggest.can_install_unattended(entry("aws-mcp"))


# ── the OAuth client ────────────────────────────────────────────────────────

def test_the_client_goes_to_the_sign_in_and_not_to_the_env_file(workspace: Path) -> None:
    code, text = shop(["install", "gmail", *CLIENT], workspace)
    assert code == 0 and "/mcp login gmail" in text and "shh-1" not in text
    spec = MCPConfig(workspace).get_spec("gmail")
    assert spec.oauth["clientId"] == "id-1.apps.googleusercontent.com" and "gmail.readonly" in spec.oauth["scopes"]
    assert "shh-1" not in spec.source.read_text() and not user_env_path().exists()
    assert auth_store_path().stat().st_mode & 0o077 == 0 or os.name == "nt"
    used = OAuthManager(spec)._client_for({}, "http://localhost:1234/callback")     # what the sign-in will send
    assert used == {"client_id": "id-1.apps.googleusercontent.com", "client_secret": "shh-1"}


def test_the_chrome_panel_installs_with_the_values_it_collected(workspace: Path, monkeypatch) -> None:
    monkeypatch.setattr(Marketplace.__init__, "__kwdefaults__", {**Marketplace.__init__.__kwdefaults__, "health_check": answers()})
    done = browser_library.install(workspace, {"tab": "connectors", "id": "slack",
                                               "env": {"SLACK_MCP_CLIENT_ID": "1.2", "SLACK_MCP_CLIENT_SECRET": "s"}})
    assert done["ok"] and "Set up first" not in done["message"]
    assert stored_client("slack")["client_secret"] == "s"


def test_the_terminal_asks_for_both_and_hides_only_the_secret(workspace: Path) -> None:
    seen, hidden = [], []
    code, _ = shop(["install", "slack"], workspace, ask_line=lambda q: seen.append(q) or "1.2",
                   ask_secret=lambda q: hidden.append(q) or "s")
    assert code == 0 and "in your browser" in seen[0] and "SLACK_MCP_CLIENT_ID" in seen[1] and "SLACK_MCP_CLIENT_SECRET" in hidden[0]


def test_one_google_client_is_reused_for_the_next_connector(workspace: Path) -> None:
    shop(["install", "gmail", *CLIENT], workspace)
    assert shop(["install", "google-drive"], workspace)[0] == 0
    assert stored_client("google-drive")["client_secret"] == "shh-1"
    assert "drive.readonly" in MCPConfig(workspace).get_spec("google-drive").oauth["scopes"]


def test_a_copy_installed_before_gets_the_client_and_keeps_its_settings(workspace: Path) -> None:
    MCPConfig(workspace).save_spec(ServerSpec.from_dict("gmail", {"type": "http", "url": entry("gmail").url, "timeout": 77}), "local")
    assert shop(["install", "gmail"], workspace)[0] == 1
    code, text = shop(["install", "gmail", *CLIENT], workspace)
    spec = MCPConfig(workspace).get_spec("gmail")
    assert code == 0 and "Added your OAuth client" in text
    assert spec.scope == "local" and spec.timeout == 77 and spec.oauth["clientId"].startswith("id-1")
    assert "already installed" in shop(["install", "gmail"], workspace)[1]


def test_the_client_can_be_changed_later(workspace: Path) -> None:
    shop(["install", "gmail", *CLIENT], workspace)
    code, _ = shop(["env", "gmail", "GOOGLE_MCP_CLIENT_ID=id-2", "GOOGLE_MCP_CLIENT_SECRET=shh-2"], workspace)
    spec = MCPConfig(workspace).get_spec("gmail")
    assert code == 0 and spec.oauth["clientId"] == "id-2" and stored_client("gmail")["client_secret"] == "shh-2"
    assert not spec.env and not user_env_path().exists()


def test_removing_the_connector_removes_its_client_secret(workspace: Path) -> None:
    shop(["install", "gmail", *CLIENT], workspace)
    assert shop(["remove", "gmail"], workspace)[0] == 0
    assert stored_client("gmail") == {}


# ── a failed install keeps nothing ──────────────────────────────────────────

KEY = "GITHUB_PERSONAL_ACCESS_TOKEN"


def test_a_failed_check_keeps_no_key(workspace: Path) -> None:
    code, text = shop(["install", "github", "--env", f"{KEY}=ghp_typed"], workspace, "failed")
    assert code == 1 and "nothing you entered was saved" in text and "ghp_typed" not in text
    assert "github" not in MCPConfig(workspace).load_specs()
    assert not user_env_path().exists() and KEY not in os.environ


def test_a_failed_check_puts_the_previous_key_back(workspace: Path) -> None:
    set_env_value(user_env_path(), KEY, "ghp_before")
    set_env_value(user_env_path(), "OTHER", "x")
    shop(["install", "github", "--env", f"{KEY}=ghp_typed"], workspace, "failed")
    text = user_env_path().read_text()
    assert "ghp_before" in text and "ghp_typed" not in text and "OTHER" in text


def test_the_check_itself_sees_the_key(workspace: Path) -> None:
    seen = []

    def check(spec, ws, timeout):
        seen.append((os.environ.get(KEY), user_env_path().exists()))
        return HealthResult("connected", tools=["t"])
    result = installer.install_connector(entry("github"), workspace, env={KEY: "ghp_typed"}, health_check=check)
    assert seen == [("ghp_typed", False)] and result.saved_env == [KEY] and "ghp_typed" in user_env_path().read_text()


def test_keep_saves_the_key_with_the_config(workspace: Path) -> None:
    shop(["install", "github", "--env", f"{KEY}=ghp_typed", "--keep"], workspace, "failed")
    assert "ghp_typed" in user_env_path().read_text() and "github" in MCPConfig(workspace).load_specs()


@pytest.mark.parametrize("stop", [KeyboardInterrupt, RuntimeError])
def test_an_interrupted_check_keeps_nothing(stop: type, workspace: Path) -> None:
    def check(spec, ws, timeout):
        raise stop()
    with pytest.raises(stop):
        installer.install_connector(entry("github"), workspace, env={KEY: "ghp_typed"}, health_check=check)
    assert "github" not in MCPConfig(workspace).load_specs() and not user_env_path().exists() and KEY not in os.environ


def test_a_failed_client_install_forgets_the_client_secret(workspace: Path) -> None:
    assert shop(["install", "gmail", *CLIENT], workspace, "failed")[0] == 1
    assert stored_client("gmail") == {} and "gmail" not in MCPConfig(workspace).load_specs()


def test_a_value_that_cannot_be_saved_leaves_nothing(workspace: Path, monkeypatch) -> None:
    monkeypatch.setattr(installer, "save_secrets", lambda values, fresh: (_ for _ in ()).throw(OSError("read-only disk")))
    code, text = shop(["install", "github", "--env", f"{KEY}=ghp_typed"], workspace)
    assert code == 1 and "read-only disk" in text and "github" not in MCPConfig(workspace).load_specs()


@pytest.mark.parametrize("answer, kept", [("cancel", False), ("keep", True), (KeyboardInterrupt, False)])
def test_cancel_in_the_guided_install_forgets_the_key(answer, kept: bool, workspace: Path, monkeypatch) -> None:
    replies = iter(["user", answer])

    def choose(*args, **kwargs):
        reply = next(replies)
        if reply is KeyboardInterrupt:
            raise reply
        return reply
    monkeypatch.setattr(browser, "choose_value", choose)
    monkeypatch.setattr(browser, "ask_text", lambda *a, **k: "ghp_typed")
    monkeypatch.setattr(browser.Browser, "next_steps", lambda self, name: None)
    monkeypatch.setattr(menus, "menus_enabled", lambda: False)
    guided = browser.Browser(Marketplace(workspace, out=lambda line: None, health_check=answers("failed")))
    if answer is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            guided.install_connector(entry("github"))
    else:
        guided.install_connector(entry("github"))
    assert ("github" in MCPConfig(workspace).load_specs()) is kept
    assert (user_env_path().exists() and "ghp_typed" in user_env_path().read_text()) is kept
