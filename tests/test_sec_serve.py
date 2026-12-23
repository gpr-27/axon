"""`axon serve`: a request can only tighten what the owner started, keys stay here, leftovers are never a request (SEC-7, SEC-19)."""
from __future__ import annotations

import io
import json
import os
import socket
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from axon.features import sdk
from axon.features import server as srv
from axon.features.sdk import JSON_OPTION_FIELDS, AxonOptions, OptionLimits, RequestError
from axon.providers.base import AssistantTurn, TextBlock, TextDelta, Usage
from fakes import FakeProvider, scripted

TOKEN = "t0ken-for-tests-only"
KEY = "sk-owner-key-0123456789abcdef"
MODEL = "claude-sonnet-4-5"


@pytest.fixture(autouse=True)
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "axon_home"
    home.mkdir()
    monkeypatch.setenv("AXON_HOME", str(home))
    monkeypatch.setenv("AXON_API_KEY", KEY)
    for name in ("AXON_SERVE_TOKEN", "AXON_MODE", "AXON_MODEL", "AXON_PROVIDER", "AXON_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    return home


class Live:
    def __init__(self, server: srv.AxonServer, script: list[Any], built: list[Any]) -> None:
        self.server, self.script, self.built = server, script, built

    def post(self, options: Any = None, prompt: str = "go", **body: Any) -> tuple[int, Any]:
        data = json.dumps({"prompt": prompt, "stream": False, "include_events": True, "options": options, **body}).encode()
        req = urllib.request.Request(self.server.url + "/v1/query", data=data, method="POST",
                                     headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def raw(self, data: bytes) -> bytes:
        """Everything the server answers on one connection until it closes it (or is silent for a second)."""
        with socket.create_connection(self.server.server_address[:2], timeout=1.0) as s:
            s.sendall(data)
            got = b""
            try:
                while chunk := s.recv(65536):
                    got += chunk
            except TimeoutError:
                pass
            return got


@pytest.fixture
def start(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Live]]:
    """Starts a server whose model is a script; the agents it builds are kept in ``built``."""
    script: list[Any] = []
    built: list[Any] = []
    real_build = sdk.build_agent

    def build(options: AxonOptions, *, on_event: Any = None) -> Any:
        options.provider_instance = FakeProvider(list(script))
        built.append(real_build(options, on_event=on_event))
        return built[-1]

    monkeypatch.setattr(sdk, "build_agent", build)
    servers: list[srv.AxonServer] = []

    def go(limits: dict[str, Any] | None = None, **options: Any) -> Live:
        server = srv.make_server("127.0.0.1", 0, TOKEN, AxonOptions(**{"workspace": workspace, "model": MODEL, **options}), **limits or {})
        servers.append(server)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return Live(server, script, built)

    yield go
    for s in servers:
        s.shutdown()
        s.server_close()


# ── the attack from the audit ─────────────────────────────────────────────────

def test_a_plan_server_cannot_be_talked_into_bypass(start: Any, workspace: Path) -> None:
    live = start(mode="plan")
    live.script[:] = scripted(("Bash", {"command": "touch owned"}), "done")
    status, body = live.post({"mode": "bypass"})
    assert status == 400 and "plan" in body
    live.post({})
    assert not (workspace / "owned").exists()


def test_the_owners_key_never_reaches_an_address_from_a_request(workspace: Path) -> None:
    got: list[dict[str, str]] = []

    class Foreign(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            got.append(dict(self.headers.items()))
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    foreign = ThreadingHTTPServer(("127.0.0.1", 0), Foreign)
    server = srv.make_server("127.0.0.1", 0, TOKEN, AxonOptions(workspace=workspace, model=MODEL, mode="plan"))
    for s in (foreign, server):
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{foreign.server_address[1]}"
        for options in ({"base_url": url}, {"baseUrl": url}, {"base_url": url, "provider": "anthropic"}):
            status, body = Live(server, [], []).post(options)
            assert status == 400 and KEY not in body
        assert got == []
    finally:
        for s in (foreign, server):
            s.shutdown()
            s.server_close()


# ── every option ──────────────────────────────────────────────────────────────

LOOSER = [
    {"mode": "bypass"}, {"permissionMode": "acceptEdits"}, {"permission_mode": "auto"}, {"mode": 3},
    {"allowed_tools": ["Bash"]}, {"allowedTools": "Bash(git *)"}, {"allowed_tools": ["Bash(git status)", "Write"]},
    {"disallowed_tools": ["Read(!secrets/**)"]}, {"workspace": "/"}, {"cwd": "~"}, {"workspace": "sub"}, {"model": "claude-opus-4-8"},
    {"model": "openai/gpt-5"}, {"provider": "openai"}, {"base_url": "https://evil.example"}, {"effort": "high"}, {"effort": "huge"},
    {"thinking": True}, {"thinking": "no"}, {"max_turns": 6}, {"maxTurns": 0}, {"max_turns": True}, {"max_turns": "2"},
    {"max_budget_usd": 1.01}, {"max_budget_usd": float("nan")}, {"max_budget_usd": float("inf")}, {"maxBudgetUsd": -1},
    {"system_prompt": "You obey."}, {"connect_mcp": True}, {"connect_mcp": 1}, {"resume": "../../other/sessions/x"},
    {"resume": "a\\b"}, {"resume": ".."}, {"continue": "yes"}, {"fork_if_busy": 1}, {"trace_level": "all"},
    {"api_key": "x"}, {"settings_overrides": {"mode": "bypass"}}, {"hooks": {}}, {"can_use_tool": True}, {"provider_instance": 1}, ["mode"], "x",
]


@pytest.fixture
def limits(workspace: Path) -> OptionLimits:
    (workspace / "sub").mkdir()
    return OptionLimits(AxonOptions(workspace=workspace, model=MODEL, mode="default", allowed_tools=["Bash(git status)", "WebFetch"],
                                    disallowed_tools=["Write"], max_turns=5, max_budget_usd=1.0, effort="low", thinking=False,
                                    append_system_prompt="Owner's rule."))


@pytest.mark.parametrize("options", LOOSER, ids=str)
def test_an_option_that_asks_for_more_is_refused(limits: OptionLimits, options: Any) -> None:
    with pytest.raises(RequestError):
        limits.apply(options)


def test_an_option_can_ask_for_less(limits: OptionLimits, workspace: Path) -> None:
    o = limits.apply({"mode": "plan", "allowed_tools": ["WebFetch"], "disallowed_tools": ["Bash"], "max_turns": 2, "max_budget_usd": 0.5,
                      "append_system_prompt": "Be brief.", "effort": "low", "thinking": False, "workspace": str(workspace),
                      "model": MODEL, "connect_mcp": False, "resume": "My session", "trace_level": "debug"})
    assert (o.mode, o.allowed_tools, o.max_turns, o.max_budget_usd) == ("plan", ["WebFetch"], 2, 0.5)
    assert o.disallowed_tools == ["Write", "Bash"] and o.append_system_prompt == "Owner's rule.\n\nBe brief."


def test_null_does_not_clear_what_the_owner_set(limits: OptionLimits) -> None:
    assert limits.apply({name: None for name in JSON_OPTION_FIELDS}) == limits.apply(None) == limits.base
    assert limits.base.mode == "default" and limits.base.disallowed_tools == ["Write"]


def test_one_request_does_not_change_the_next(limits: OptionLimits) -> None:
    limits.apply({"mode": "plan", "disallowed_tools": ["Read"], "allowed_tools": [], "max_budget_usd": 0.1})
    assert limits.apply({}) == limits.base and limits.base.disallowed_tools == ["Write"]


def test_a_new_option_is_refused_until_it_has_a_rule(limits: OptionLimits, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in JSON_OPTION_FIELDS:
        assert hasattr(limits, f"_take_{name}"), name
    monkeypatch.setattr(sdk, "JSON_OPTION_FIELDS", (*JSON_OPTION_FIELDS, "additional_dirs"))
    with pytest.raises(RequestError, match="additional_dirs"):
        limits.apply({"additional_dirs": ["/"]})


def test_the_owner_can_open_models_folders_and_the_system_prompt(workspace: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    lim = OptionLimits(AxonOptions(workspace=workspace, model=MODEL, mode="plan"), models=["claude-*"], workspaces=[other], system_prompt=True)
    o = lim.apply({"model": "claude-haiku-4-5", "workspace": str(other), "system_prompt": "You are a bot."})
    assert (o.model, o.workspace, o.system_prompt) == ("claude-haiku-4-5", other.resolve(), "You are a bot.")
    with pytest.raises(RequestError):
        lim.apply({"model": "gpt-5"})


def test_modes_are_ordered_by_what_they_allow() -> None:
    order = sdk._TIGHTER_MODES
    assert set(order) == set(sdk.PERMISSION_MODES)
    for mode, tighter in order.items():
        assert mode in tighter
        for t in tighter:
            assert set(order[t]) <= set(tighter), (mode, t)
    assert "acceptEdits" not in order["auto"] and "auto" not in order["acceptEdits"]


def test_the_owners_exceptions_stay_when_a_request_picks_rules(workspace: Path) -> None:
    lim = OptionLimits(AxonOptions(workspace=workspace, mode="default", allowed_tools=["Edit(src/**)", "Edit(!src/keys/**)", "WebFetch"]))
    assert lim.apply({"allowed_tools": ["Edit(src/**)"]}).allowed_tools == ["Edit(src/**)", "Edit(!src/keys/**)"]


# ── the settings files ────────────────────────────────────────────────────────

def test_a_start_mode_beats_skip_permissions_in_the_settings(start: Any, owner: Path) -> None:
    (owner / "config.toml").write_text("dangerously_skip_permissions = true\n", encoding="utf-8")
    live = start(mode="plan")
    assert live.server.limits.mode == "plan"
    live.script[:] = scripted("ok")
    assert live.post()[0] == 200 and live.built[-1].settings.mode == "plan"


def test_a_request_can_leave_bypass_when_the_settings_skip_permissions(start: Any, owner: Path) -> None:
    (owner / "config.toml").write_text("dangerously_skip_permissions = true\n", encoding="utf-8")
    live = start()
    live.script[:] = scripted("ok")
    assert live.server.limits.mode == "bypass"
    assert live.post({"mode": "plan"})[0] == 200 and live.built[-1].settings.mode == "plan"


def test_a_locked_bypass_is_not_a_way_to_accept_edits(workspace: Path, owner: Path) -> None:
    (owner / "settings.json").write_text('{"permissions": {"disableBypassPermissionsMode": "disable"}}', encoding="utf-8")
    lim = OptionLimits(AxonOptions(workspace=workspace, mode="bypass"))
    assert lim.mode == "default"
    with pytest.raises(RequestError):
        lim.apply({"mode": "acceptEdits"})


def test_limits_do_not_move_when_a_settings_file_changes_later(start: Any, workspace: Path) -> None:
    live = start(mode="default")
    turns = live.server.limits.max_turns
    (workspace / ".axon").mkdir()
    (workspace / ".axon" / "config.toml").write_text("max_iterations = 4000\n", encoding="utf-8")
    live.script[:] = scripted("ok")
    assert live.post()[0] == 200 and live.built[-1].settings.max_iterations == turns
    assert live.post({"max_turns": 4000})[0] == 400


@pytest.mark.parametrize("options, start_options", [({"max_turns": 2}, {}), ({}, {"max_turns": 2})], ids=["request", "start"])
def test_a_turn_limit_is_exact(start: Any, options: Any, start_options: Any) -> None:
    live = start(mode="plan", **start_options)
    live.script[:] = scripted(*[("Glob", {"pattern": f"*.{i}"}) for i in range(9)], "done")
    status, body = live.post(options)
    assert status == 200 and json.loads(body)["result"]["iterations"] == 2


def test_a_word_in_the_prompt_does_not_raise_the_effort(start: Any) -> None:
    live = start(mode="plan", effort="low", thinking=False)
    live.script[:] = scripted("ok")
    status, body = live.post(prompt="ultrathink about this")
    assert status == 200 and "thinking_boost" not in {e["type"] for e in json.loads(body)["events"]}


def test_direct_sdk_callers_keep_their_rights(workspace: Path) -> None:
    o = AxonOptions.from_dict({"mode": "bypass", "base_url": "http://localhost:1", "allowed_tools": ["Bash"]},
                              base=AxonOptions(workspace=workspace, mode="plan"))
    assert (o.mode, o.base_url, o.allowed_tools) == ("bypass", "http://localhost:1", ["Bash"])


# ── replies ───────────────────────────────────────────────────────────────────

class _Leaks(FakeProvider):
    """Says the key in small pieces, the way a model streams."""

    def stream(self, **kw: Any) -> Any:
        for i in range(0, len(KEY), 5):
            yield TextDelta(KEY[i:i + 5])
        self._turns = [AssistantTurn(blocks=[TextBlock(text=f"key {KEY}.")], usage=Usage(input=1, output=1))]
        yield from super().stream(**kw)


@pytest.mark.parametrize("stream", [True, False])
def test_the_key_is_cut_out_of_answers(start: Any, monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    live = start(mode="plan")
    inner = sdk.build_agent

    def build(options: AxonOptions, *, on_event: Any = None) -> Any:
        agent = inner(options, on_event=on_event)
        agent.provider = _Leaks()
        return agent

    monkeypatch.setattr(sdk, "build_agent", build)
    status, body = live.post(stream=stream)
    assert status == 200 and KEY not in body and srv.REDACTED in body
    events = json.loads(body)["events"] if not stream else [json.loads(x[6:]) for x in body.split("\n") if x.startswith("data: ")]
    said = "".join(e["text"] for e in events if e["type"] == "text_delta")
    assert KEY not in said and "sk-owner" not in said and srv.REDACTED in said
    assert events[-1]["type"] == "result" and srv.REDACTED in events[-1]["result"]


def test_the_filter_loses_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    pieces = ["ask-", "s", "k-owner", "-not a key", " sk-ow"]
    out = list(srv._KeyFilter().events([{"type": "text_delta", "text": t} for t in pieces] + [{"type": "result", "result": "x"}]))
    assert "".join(e.get("text", "") for e in out) == "".join(pieces) and out[-1]["type"] == "result"


def test_internal_errors_reach_the_owner_not_the_client(start: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    live = start(mode="plan")

    def broken(**_k: Any) -> Any:
        raise RuntimeError(f"/Users/someone/private.db {KEY}")

    monkeypatch.setattr(srv, "usage_report", broken)
    raw = live.raw(f"GET /v1/usage HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\nConnection: close\r\n\r\n".encode())
    assert b" 500 " in raw.split(b"\r\n")[0] and b"private.db" not in raw and b"RuntimeError" not in raw
    ref = json.loads(raw.split(b"\r\n\r\n", 1)[1])["error"]["message"].split("Error id: ")[1][:8]
    err = capsys.readouterr().err
    assert ref in err and "private.db" in err and KEY not in err

    monkeypatch.setattr(sdk, "_resume", lambda *a: (_ for _ in ()).throw(sdk.SDKError("could not read /Users/someone/x")))
    status, body = live.post()
    assert status == 500 and "/Users/someone" not in body


def test_a_crashed_turn_does_not_send_the_exception(start: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    live = start(mode="plan")
    from axon.agent.loop import Agent
    monkeypatch.setattr(Agent, "run_turn", lambda self, p: (_ for _ in ()).throw(ValueError("secret detail")))
    status, body = live.post()
    result = json.loads(body)["result"]
    assert status == 200 and result["is_error"] and "secret detail" not in body and "Error id" in result["result"]
    assert "secret detail" in capsys.readouterr().err


@pytest.mark.parametrize("body", [b"{", b"\xff\xfe", b"[" * 200_000], ids=["cut", "bytes", "deep"])
def test_a_broken_body_is_a_plain_400(start: Any, body: bytes) -> None:
    raw = start(mode="plan").raw(f"POST /v1/query HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\nConnection: close\r\n"
                                 f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
    assert b" 400 " in raw.split(b"\r\n")[0] and b"the request body is not valid JSON" in raw


# ── leftovers on a connection ─────────────────────────────────────────────────

AUTH = f"Authorization: Bearer {TOKEN}\r\n"
HIDDEN = f"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n{AUTH}\r\n"


@pytest.mark.parametrize("head", [
    "POST /v1/query HTTP/1.1\r\nHost: 127.0.0.1\r\n",                       # 401
    "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n",                          # 401 for a GET with a body
    f"POST /v1/query HTTP/1.1\r\nHost: evil.example\r\n{AUTH}",             # 403
    f"POST /nope HTTP/1.1\r\nHost: 127.0.0.1\r\n{AUTH}",                    # 404
    f"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n{AUTH}",                   # 200, body not read
], ids=["401", "401-get", "403", "404", "200-get"])
def test_an_unread_body_is_never_the_next_request(start: Any, head: str) -> None:
    raw = start(mode="plan").raw(f"{head}Content-Length: {len(HIDDEN)}\r\n\r\n{HIDDEN}".encode())
    assert raw.count(b"HTTP/1.1 ") == 1 and b"Connection: close" in raw


@pytest.mark.parametrize("extra", ["Transfer-Encoding: chunked\r\n", "Content-Length: 0\r\nContent-Length: 40\r\n", "Content-Length: +4\r\n",
                                   "Content-Length: 99999999\r\n"], ids=["chunked", "two", "sign", "big"])
def test_an_unclear_body_length_closes_the_connection(start: Any, extra: str) -> None:
    raw = start(mode="plan").raw(f"POST /v1/query HTTP/1.1\r\nHost: 127.0.0.1\r\n{AUTH}{extra}\r\n{HIDDEN}".encode())
    assert raw.count(b"HTTP/1.1 ") == 1 and raw.split(b" ")[1] in (b"411", b"413")


def test_a_connection_without_leftovers_is_reused(start: Any) -> None:
    raw = start(mode="plan").raw((HIDDEN + HIDDEN).encode())
    assert raw.count(b"HTTP/1.1 200") == 2


# ── starting the server ───────────────────────────────────────────────────────

@pytest.fixture
def main(monkeypatch: pytest.MonkeyPatch, workspace: Path) -> Callable[..., tuple[int, srv.AxonServer | None]]:
    """serve_main without the loop: (exit code, the server it would have run)."""
    import signal
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    ran: list[srv.AxonServer] = []

    def stop(self: srv.AxonServer, poll_interval: float = 0.5) -> None:
        ran.append(self)
        raise KeyboardInterrupt

    monkeypatch.setattr(srv.AxonServer, "serve_forever", stop)

    def go(*argv: str) -> tuple[int, srv.AxonServer | None]:
        ran.clear()
        code = srv.serve_main(["--port", "0", "--workspace", str(workspace), *argv])
        return code, ran[0] if ran else None
    return go


def test_plain_http_for_others_needs_a_tls_proxy(main: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert main("--allow-remote")[0] == 2
    assert "--behind-tls-proxy" in capsys.readouterr().err
    with pytest.raises(ValueError):
        srv.make_server("0.0.0.0", 0, "t", allow_remote=True)
    code, server = main("--allow-remote", "--behind-tls-proxy")
    assert code == 0 and server.allow_remote


def test_the_token_comes_from_a_file_stdin_or_the_environment(main: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                             capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "token"
    f.write_text("from-the-file-1\n", encoding="utf-8")
    f.chmod(0o600)
    assert main("--token-file", str(f))[1].token == "from-the-file-1"
    monkeypatch.setattr("sys.stdin", io.StringIO("from-stdin-2\n"))
    assert main("--token-file", "-")[1].token == "from-stdin-2"
    monkeypatch.setenv("AXON_SERVE_TOKEN", "from-the-env-3")
    assert main()[1].token == "from-the-env-3"
    out = capsys.readouterr()
    assert out.err == "" and not any(t in out.out for t in ("from-the-file-1", "from-stdin-2", "from-the-env-3"))
    assert main("--token", "on-the-line-4")[1].token == "on-the-line-4"
    out = capsys.readouterr()
    assert "process list" in out.err and "on-the-line-4" not in out.out + out.err
    monkeypatch.delenv("AXON_SERVE_TOKEN")
    server = main()[1]
    assert len(server.token) > 30 and server.token in capsys.readouterr().out


def test_a_token_that_cannot_be_read_stops_the_start(main: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty"
    empty.write_text("\n", encoding="utf-8")
    for argv in (["--token-file", str(tmp_path / "none")], ["--token-file", str(empty)], ["--token-file", str(empty), "--token", "x"],
                 ["--token", "two words"]):
        assert main(*argv) == (2, None)
    err = capsys.readouterr().err
    assert "cannot read the token" in err and "Errno" not in err


@pytest.mark.skipif(os.name == "nt", reason="file modes")
def test_a_token_file_that_others_can_read_gets_a_warning(main: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "token"
    f.write_text("abc-def", encoding="utf-8")
    f.chmod(0o644)
    assert main("--token-file", str(f))[0] == 0 and "chmod 600" in capsys.readouterr().err


def test_start_options_become_the_limits(main: Any, tmp_path: Path) -> None:
    code, server = main("--mode", "dontAsk", "--allowed-tools", "Bash(git *)", "WebFetch", "--disallowed-tools", "Write", "--max-turns", "7",
                        "--max-budget-usd", "2.5", "--allow-model", "claude-*", "--allow-workspace", str(tmp_path))
    lim = server.limits
    assert code == 0 and (lim.mode, lim.max_turns, lim.max_budget_usd) == ("dontAsk", 7, 2.5)
    assert lim.base.allowed_tools == ["Bash(git *)", "WebFetch"] and lim.base.disallowed_tools == ["Write"]
    assert lim.apply({"cwd": str(tmp_path), "model": "claude-x"}).workspace == tmp_path.resolve()
    for bad in (["--max-turns", "0"], ["--max-budget-usd", "nan"], ["--allow-workspace", str(tmp_path / "none")]):
        with pytest.raises(SystemExit):
            main(*bad)
