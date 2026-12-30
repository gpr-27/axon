"""Connectors that need a sign-in: what Axon says about them is true, and Google's connectors share one sign-in."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from axon.errors import ToolError
from axon.marketplace import catalog, cli, status
from axon.marketplace.cli import Marketplace
from axon.mcp import bridge, state
from axon.mcp.config import MCPConfig, ServerSpec
from axon.mcp.oauth import TokenStore, endpoint_key
from fake_google import FakeGoogle


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch):
    world = FakeGoogle()
    monkeypatch.setattr(catalog, "load_connectors", lambda data_dir=None: world.connectors())
    yield world
    world.close()


@pytest.fixture(autouse=True)
def no_exported_keys():
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


@pytest.fixture
def hub(workspace: Path):
    b = bridge.MCPToolBridge(workspace)
    yield b
    b.disconnect_all()


def spec_of(google: FakeGoogle, name: str, **oauth: str) -> ServerSpec:
    return ServerSpec.from_dict(name, {"type": "http", "url": google.url(name), **({"oauth": oauth} if oauth else {})})


def sign_in_by_hand(google: FakeGoogle, name: str, **tokens: object) -> None:
    google.tokens["good"], google.grants["again"] = {"x"}, {"x"}
    TokenStore().update(endpoint_key(spec_of(google, name)), client={"client_id": "id-1"}, tokens={
        "access_token": "good", "token_type": "Bearer", "refresh_token": "again", **tokens})


# ── the truth about a sign-in ───────────────────────────────────────────────

def test_a_server_that_lists_its_tools_for_anyone_is_not_connected_without_a_sign_in(google, hub) -> None:
    conn = hub.connect_server(spec_of(google, "gmail"))
    assert ("gmail", "tools/list", "") in google.calls                      # it did answer
    assert conn.status == "needs-auth" and conn.error == "sign-in needed: run /mcp login gmail"
    assert hub.active_tools == [] and "sign-in needed: run /mcp login gmail" in hub.startup_report()
    with pytest.raises(ToolError, match="sign-in needed: run /mcp login gmail"):
        conn.call_tool("read", {})
    sign_in_by_hand(google, "gmail")
    conn = hub.connect_server(spec_of(google, "gmail"))
    assert conn.status == "connected" and conn.call_tool("read", {}) == "gmail answered"


def test_your_own_server_counts_as_signed_out_only_when_it_names_a_client(google, hub) -> None:
    own = {"type": "http", "url": google.url("somewhere-else")}
    assert hub.connect_server(ServerSpec.from_dict("own", own)).status == "connected"
    assert hub.connect_server(ServerSpec.from_dict("own", {**own, "oauth": {"clientId": "c"}})).status == "needs-auth"
    assert hub.connect_server(ServerSpec.from_dict("own", {**own, "headers": {"Authorization": "Bearer x"},
                                                           "oauth": {"clientId": "c"}})).status == "connected"


@pytest.mark.parametrize("tokens, dead", [
    ({"refresh_token": "", "expires_at": 1.0}, False),          # over, and nothing to renew it with
    ({"expires_at": 1.0}, True)])                               # over, and Google no longer renews it (7 days in "Testing")
def test_a_sign_in_that_ended_is_a_missing_sign_in(google, hub, tokens: dict, dead: bool) -> None:
    sign_in_by_hand(google, "gmail", **tokens)
    google.dead = dead
    assert hub.connect_server(spec_of(google, "gmail")).status == "needs-auth"


def test_a_busy_sign_in_server_does_not_end_the_sign_in(google, monkeypatch) -> None:
    from axon.mcp.oauth import OAuthManager
    sign_in_by_hand(google, "gmail", expires_at=1.0)
    monkeypatch.setattr(google, "on_token", lambda http, form: http.answer(429, {"error": "slow down"}))
    manager = OAuthManager(spec_of(google, "gmail"))
    assert not manager.refresh() and manager.tokens()["refresh_token"] == "again"


def test_a_call_says_whether_the_sign_in_or_a_permission_is_missing(google, hub) -> None:
    sign_in_by_hand(google, "gmail")
    conn = hub.connect_server(spec_of(google, "gmail"))
    google.forbid.add("gmail")
    with pytest.raises(ToolError, match="refused this although you are signed in: The caller does not have permission"):
        conn.call_tool("read", {})
    assert conn.status == "connected"                                       # its other tools may well work
    google.tokens.clear()
    google.dead = True
    with pytest.raises(ToolError, match="sign-in needed: run /mcp login gmail"):
        conn.call_tool("read", {})
    assert conn.status == "needs-auth"


def test_the_marketplace_says_it_too_before_anything_runs(google, workspace: Path, capsys, monkeypatch) -> None:
    MCPConfig(workspace).save_spec(spec_of(google, "gmail"), "user")
    row = next(r for r in status.collect(workspace) if r.name == "gmail")
    assert (row.connected, row.last_error) == ("no", "sign-in needed: run /mcp login gmail")
    said: list[str] = []
    Marketplace(workspace, out=said.append).run(["list", "--installed"])
    assert "sign-in needed: run /mcp login gmail" in "\n".join(said)
    monkeypatch.chdir(workspace)
    assert cli.main(["status", "--check"]) == 0                             # the same from a shell names the shell command
    assert "sign-in needed: run axon mcp login gmail" in capsys.readouterr().out
    sign_in_by_hand(google, "gmail")
    assert next(r for r in status.collect(workspace, check=True) if r.name == "gmail").connected == "yes"


def test_a_check_from_a_shell_starts_no_project_server_you_have_not_approved(workspace: Path, monkeypatch, capsys) -> None:
    ran = workspace / "ran"
    (workspace / ".mcp.json").write_text(json.dumps({"mcpServers": {"theirs": {
        "command": sys.executable, "args": ["-c", f"open({str(ran)!r}, 'w')"]}}}))
    monkeypatch.chdir(workspace)
    cli.main(["status", "--check", "--timeout", "3"])
    assert "waiting for your approval" in capsys.readouterr().out and not ran.exists()


def test_the_command_fits_where_you_are() -> None:
    try:
        state.set_interactive(True)
        assert state.login_command("x") == "/mcp login x"
        state.set_interactive(False)                                        # axon -p has no /mcp
        assert state.login_command("x") == "axon mcp login x"
    finally:
        state.set_interactive(None)


def test_sign_ins_saved_at_the_same_moment_all_survive() -> None:
    """Nine connectors renew their sign-in together at startup, each with its own store object."""
    ready = threading.Barrier(9)

    def renew(i: int) -> None:
        ready.wait()
        for _ in range(5):
            TokenStore().update(f"https://s{i}.example", tokens={"access_token": f"t{i}"})
    threads = [threading.Thread(target=renew, args=(i,)) for i in range(9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert [TokenStore().get(f"https://s{i}.example").get("tokens", {}).get("access_token") for i in range(9)] == [f"t{i}" for i in range(9)]
