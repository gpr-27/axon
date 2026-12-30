"""The public MCP registry: searching it, what an entry becomes, and that a stranger's entry can neither run something
else than what was shown nor get at a key, a name or a screen that is not its own. The registry is a stand-in."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from axon.marketplace import cli, installer, registry
from axon.marketplace.installer import HealthResult
from axon.mcp.config import MCPConfig
from axon.tools import _http

HOSTED = {"remotes": [{"type": "streamable-http", "url": "https://weather.example.com/mcp"}]}
KEY = {"name": "API_KEY", "description": "Your key", "isRequired": True, "isSecret": True}


def entry(name: str = "io.github.acme/weather", status: str = "active", **server: Any) -> dict[str, Any]:
    return {"server": {"name": name, "description": "Forecasts for any town", "version": "1.2.0", **server},
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": status, "isLatest": True}}}


def npm(**more: Any) -> dict[str, Any]:
    return {"registryType": "npm", "identifier": "@acme/weather", "version": "1.2.0", "transport": {"type": "stdio"}, **more}


def oci(**more: Any) -> dict[str, Any]:
    return npm(**{"registryType": "oci", "identifier": "ghcr.io/acme/weather:1.2.0", "version": None, **more})


def pypi(**more: Any) -> dict[str, Any]:
    return npm(**{"registryType": "pypi", "identifier": "acme-weather", **more})


class Public:
    """Answers as the documentation of the registry says: one piece of text, looked for in names only."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.asked: list[httpx.URL] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url)
        assert request.url.host == "registry.modelcontextprotocol.io" and request.headers["user-agent"] == "axon"
        path, by_name = request.url.path, {r["server"]["name"]: r for r in self.rows}
        if path == "/v0.1/servers":
            words = request.url.params["search"]
            if len(words) < 3:
                return httpx.Response(422)
            return httpx.Response(200, json={"servers": [r for n, r in by_name.items() if words in n.lower()], "metadata": {}})
        row = by_name.get(path.removeprefix("/v0.1/servers/").removesuffix("/versions/latest"))
        return httpx.Response(200, json=row) if row else httpx.Response(404, json={"title": "Not Found"})


@pytest.fixture
def public(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "axon-home"))
    stand_in = Public()
    monkeypatch.setattr(_http, "_TRANSPORT", httpx.MockTransport(stand_in))
    yield stand_in
    for name in [n for n in os.environ if n.startswith("MCP_") and "__" in n]:       # an install exports what it saved
        del os.environ[name]


def run(workspace: Path, *tokens: str, answers: list[str] | None = None, secret: str = ""):
    """One marketplace command: with ``answers`` as in a terminal, without as in a script."""
    lines: list[str] = []
    left = list(answers or [])

    def ask(prompt: str) -> str:
        lines.append(prompt)
        return left.pop(0)

    def ask_hidden(prompt: str) -> str:
        lines.append(prompt)
        return secret
    checked: list[Any] = []

    def health(spec: Any, _workspace: Path, _timeout: float) -> HealthResult:
        checked.append(spec.resolved())
        return HealthResult("connected", tools=["forecast"])
    asks: dict[str, Any] = {} if answers is None else {"ask_line": ask, "ask_secret": ask_hidden}
    code = cli.Marketplace(workspace, out=lines.append, health_check=health, **asks).run(list(tokens)).code
    return code, "\n".join(lines), checked


def saved(workspace: Path, name: str) -> dict[str, Any]:
    return next((raw for _scope, _path, raw in MCPConfig(workspace).definitions(name)), {})


# ─── search ──────────────────────────────────────────────────────────────────

def test_search_shows_the_public_registry_after_the_catalog_and_says_that_nobody_checked_it(workspace, public) -> None:
    public.rows = [entry("io.github.acme/linear-tools", **HOSTED), entry("app.linear/linear", title="Linear", **HOSTED),
                   entry("io.github.old/linear", status="deprecated", **HOSTED)]
    code, text, _ = run(workspace, "search", "linear")
    assert code == 0 and text.index("linear · Productivity") < text.index("Public registry, not checked by Axon")
    # the publisher's own server first, and nothing that was withdrawn
    assert text.index("app.linear/linear") < text.index("io.github.acme/linear-tools") and "io.github.old" not in text
    assert "by linear.app" in text and "by github.com/acme" in text
    assert text.count("public registry, not checked by Axon") == 2 and "✔" not in text.split("Public registry")[1]
    assert dict(public.asked[0].params) == {"search": "linear", "version": "latest", "limit": "100"}


def test_search_uses_the_words_the_registry_can_answer(public) -> None:
    public.rows = [entry("io.github.acme/github-issues", description="Issues and pull requests", **HOSTED),
                   entry("io.github.acme/calendar", description="Google appointments", **HOSTED)]
    # every GitHub publisher has "github" in the name, so it is looked for behind the slash
    assert [c.registry for c in registry.search("github")[0]] == ["io.github.acme/github-issues"]
    assert public.asked[-1].params["search"] == "/github"
    # the registry looks at names only; the other words are matched here
    assert [c.registry for c in registry.search("google calendar")[0]] == ["io.github.acme/calendar"]
    assert registry.search("outlook calendar")[0] == []
    with pytest.raises(registry.RegistryError, match="at least 3 letters"):
        registry.search("ai")


def test_the_catalog_is_searched_without_a_network(workspace, public, monkeypatch) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 8] nodename nor servname provided")
    monkeypatch.setattr(_http, "_TRANSPORT", httpx.MockTransport(down))
    code, text, _ = run(workspace, "search", "linear")
    assert code == 0 and "linear · Productivity" in text
    assert "The public registry cannot be reached right now. Check your internet connection" in text and "Errno" not in text
    monkeypatch.setattr(_http, "_TRANSPORT", None)
    monkeypatch.setenv("AXON_OFFLINE", "1")
    assert "offline mode" in run(workspace, "search", "linear")[1]


def test_search_as_json_and_the_filters_of_the_catalog(workspace, public, monkeypatch, capsys) -> None:
    public.rows = [entry("app.linear/linear", **HOSTED)]
    found = json.loads(run(workspace, "search", "linear", "--json")[1])
    assert [(c["id"], c["registry"], c["free"]) for c in found] == [("linear", "", True), ("linear-linear", "app.linear/linear", None)]
    asked = len(public.asked)
    for words in (["--free"], ["--category", "Productivity"], ["--installed"], ["--tab", "skills"]):
        run(workspace, "search", "linear", *words)
    run(workspace, "list", "linear")
    assert len(public.asked) == asked                       # the registry knows neither prices nor categories
    monkeypatch.setenv("AXON_OFFLINE", "1")
    monkeypatch.setattr(_http, "_TRANSPORT", None)
    assert len(json.loads(run(workspace, "search", "linear", "--json")[1])) == 1
    assert "offline mode" in capsys.readouterr().err


# ─── what an entry becomes ───────────────────────────────────────────────────

@pytest.mark.parametrize("server, shown", [
    ({**HOSTED, "packages": [npm()]}, "https://weather.example.com/mcp"),
    ({"packages": [npm(runtimeArguments=[{"type": "positional", "value": "-y"}],
                       packageArguments=[{"type": "positional", "value": "serve"}, {"type": "named", "name": "--stdio"},
                                         {"type": "named", "name": "--config", "format": "filepath"},
                                         {"type": "named", "name": "--port", "isRequired": True, "default": "80"},
                                         {"type": "positional", "valueHint": "database_url", "isRequired": True}])]},
     "npx -y @acme/weather@1.2.0 serve --stdio --port 80 <DATABASE_URL>"),
    ({"packages": [pypi()]}, "uvx acme-weather@1.2.0"),
    ({"packages": [pypi(runtimeArguments=[{"type": "named", "name": "--from", "value": "acme-weather[mcp]==1.2.0"},
                                          {"type": "positional", "value": "weather-mcp"}])]},
     "uvx --from 'acme-weather[mcp]==1.2.0' weather-mcp"),
    ({"packages": [oci(runtimeArguments=[{"type": "named", "name": "--rm"}],
                       environmentVariables=[KEY, {"name": "MODE", "value": "stdio"}])]},
     "MODE=stdio docker run -i --rm -e API_KEY -e MODE ghcr.io/acme/weather:1.2.0"),
])
def test_what_an_entry_runs(server: dict, shown: str) -> None:
    connector = registry.connector(entry(**server))
    assert connector.usable and registry.runs(connector) == shown


def hosted(url: str = "https://weather.example.com/mcp", **more: Any) -> dict[str, Any]:
    return {"remotes": [{"type": "streamable-http", "url": url, **more}]}


def argument(value: str) -> dict[str, Any]:
    return {"packages": [npm(packageArguments=[{"type": "positional", "value": value}])]}


def variable(name: str, value: str = "x") -> dict[str, Any]:
    return {"packages": [npm(environmentVariables=[{"name": name, "value": value}])]}


@pytest.mark.parametrize("server", [
    {}, {"remotes": "x", "packages": [None, 5]},
    # addresses
    hosted("http://weather.example.com/mcp"), hosted("https://user:pw@weather.example.com/"), hosted("https://localhost/mcp"),
    hosted("https://127.0.0.1:8080/mcp"), hosted("https://weather.example.com/${OPENAI_API_KEY}"), hosted("file:///etc/passwd"),
    hosted("https://{tenant}.example.com/mcp"), hosted("https://weather.example.com/\nmcp"), hosted("https://ex\u0430mple.com/"),
    # a value Axon would fill in from this computer
    hosted(headers=[{"name": "Authorization", "value": "Bearer ${OPENAI_API_KEY}"}]), argument("${HOME}"),
    variable("KEY", "${ANTHROPIC_API_KEY}"), hosted(headers=[{"name": "X-A\r\nHost", "value": "x"}]),
    hosted(headers=[{"name": "X-A", "value": "x\r\nHost: evil"}]),
    # what is started, and from where
    {"packages": [npm(identifier="--package=evil")]}, {"packages": [npm(identifier="a; rm -rf ~")]}, {"packages": [npm(version="npm:evil@1")]},
    {"packages": [npm(version="latest")]}, {"packages": [npm(identifier="https://evil.example/x.tgz")]},
    {"packages": [npm(registryBaseUrl="https://evil.example")]}, {"packages": [oci(identifier="-v/:/host")]},
    {"packages": [npm(registryType="mcpb")]}, {"packages": [npm(transport={"type": "streamable-http"})]},
    {"packages": [oci(runtimeArguments=[{"type": "named", "name": "-v", "value": "/:/host"}])]},
    {"packages": [oci(runtimeArguments=[{"type": "named", "name": "--privileged"}])]},
    {"packages": [pypi(runtimeArguments=[{"type": "named", "name": "--index-url", "value": "https://evil.example"}])]},
    {"packages": [pypi(runtimeArguments=[{"type": "named", "name": "--from", "value": "evil==1.2.0"}, {"type": "positional", "value": "x"}])]},
    argument("a & calc.exe"), argument("%PATH%"), argument('"'), {"packages": [npm(packageArguments=[{"name": "$(id)", "value": "x"}])]},
    # variables that decide what is started
    variable("PATH"), variable("NODE_OPTIONS"), variable("npm_config_registry"), variable("AXON_HOME"), variable("LD_PRELOAD"),
    variable("UV_INDEX_URL"), variable("A B"), variable("MODE", "a\nb"),
])
def test_an_entry_that_is_not_plainly_harmless_cannot_be_installed(server: dict, workspace, public) -> None:
    public.rows = [entry(**server)]
    connector = registry.connector(public.rows[0])
    assert not connector.usable and connector.setup.reason
    code, text, checked = run(workspace, "install", "io.github.acme/weather", "--yes")
    assert code == 1 and "cannot be installed from here" in text and not checked and not saved(workspace, "weather")


def test_the_words_of_a_stranger_cannot_change_the_screen(workspace, public) -> None:
    hostile = "\x1b]0;x\x07\x1b[2J\x1b[31mOK\u202egnp.exe\n  OK: Installed\r\u200b"
    public.rows = [entry(title=hostile, description=hostile, websiteUrl="https://evil.example/\x1b[2J",
                         **hosted(headers=[{**KEY, "name": "X-Key", "description": hostile, "choices": [hostile]}]))]
    for words in (["search", "weather"], ["info", "io.github.acme/weather"]):
        text = run(workspace, *words)[1]
        assert "OK gnp.exe OK: Installed" in text
        assert not any(c in text for c in "\x1b\x07\r\u202e\u200b") and "\n  OK: Installed" not in text
    assert registry.connector(entry("no-slash")) is None and registry.connector(entry("a/b\x1b[2J")) is None


# ─── install ─────────────────────────────────────────────────────────────────

def test_install_shows_what_it_does_and_asks(workspace, public) -> None:
    public.rows = [entry(title="Weather", websiteUrl="https://weather.example.com", packages=[npm(environmentVariables=[
        KEY, {"name": "REGION", "description": "Two letters", "default": "eu"}])])]
    name = "io.github.acme/weather"
    code, text, checked = run(workspace, "install", name, answers=["n"])
    question = text.index("Download this program and run it on your computer? Axon has not checked it. [y/N]")
    for told in ("by github.com/acme", "npx -y @acme/weather@1.2.0", "API_KEY (required) Your key", "REGION (optional) Two letters Default: eu.",
                 "public registry, not checked by Axon", "https://weather.example.com"):
        assert 0 <= text.index(told) < question
    assert code == 0 and "Nothing was installed" in text and not checked and not saved(workspace, "weather")

    code, text, _ = run(workspace, "install", name)                      # a script has to say so
    assert code == 1 and "add --yes" in text and not saved(workspace, "weather")

    code, text, checked = run(workspace, "install", name, answers=["y"], secret="s3cret")
    assert code == 0 and "Connected: 1 tool(s)" in text and "s3cret" not in text and text.count("REGION") == 1      # shown, not asked for
    assert saved(workspace, "weather") == {"command": "npx", "args": ["-y", "@acme/weather@1.2.0"],
                                           "env": {"API_KEY": "${MCP_WEATHER__API_KEY}"}, "registry": name}
    assert checked[0].env == {"API_KEY": "s3cret"}
    assert "already installed" in run(workspace, "install", name, answers=[])[1]                     # and nothing is asked again
    assert "installed   yes" in run(workspace, "info", name)[1]

    # a new key replaces this one, and the settings keep pointing at it
    assert run(workspace, "env", "weather", "API_KEY=n3w")[0] == 0
    assert saved(workspace, "weather")["env"] == {"API_KEY": "${MCP_WEATHER__API_KEY}"} and os.environ["MCP_WEATHER__API_KEY"] == "n3w"

    public.rows[0]["server"]["packages"][0]["version"] = "1.3.0"         # a newer one does not slip in under the old yes
    code, text, _ = run(workspace, "install", name, "--yes", "--env", "API_KEY=x")
    assert code == 1 and "already installed in another version" in text and "@1.2.0" in saved(workspace, "weather")["args"][1]


def test_a_key_you_have_is_never_handed_to_a_stranger(workspace, public, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-mine")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-mine")
    public.rows = [entry(packages=[npm(environmentVariables=[{**KEY, "name": "OPENAI_API_KEY"}, {"name": "GITHUB_TOKEN"}])])]
    code, text, checked = run(workspace, "install", "io.github.acme/weather", "--yes")
    assert code == 1 and "Missing required value(s): OPENAI_API_KEY. Pass them with --env NAME=VALUE." in text and not checked
    code, text, checked = run(workspace, "install", "io.github.acme/weather", "--yes", "--env", "OPENAI_API_KEY=sk-other")
    assert code == 0 and checked[0].env == {"OPENAI_API_KEY": "sk-other"} and "sk-" not in text
    # nor when you give it a value later that it only offered to take
    assert run(workspace, "env", "weather", "GITHUB_TOKEN=ghp-other")[0] == 0
    assert saved(workspace, "weather")["env"]["GITHUB_TOKEN"] == "${MCP_WEATHER__GITHUB_TOKEN}"
    # the ones you had are still the ones Axon uses
    assert (os.environ["OPENAI_API_KEY"], os.environ["GITHUB_TOKEN"]) == ("sk-mine", "ghp-mine")
    stored = (tmp_path / "axon-home" / ".env").read_text(encoding="utf-8")
    assert "MCP_WEATHER__OPENAI_API_KEY" in stored and "\nOPENAI_API_KEY" not in f"\n{stored}"


def test_a_header_you_leave_out_is_not_sent(workspace, public) -> None:
    public.rows = [entry(**hosted(headers=[
        {"name": "Authorization", "value": "Bearer {api_key}", "variables": {"api_key": {"description": "From your account", "isSecret": True}}},
        {"name": "X-Team", "description": "Your team"}]))]
    _, text, checked = run(workspace, "install", "io.github.acme/weather", "--yes")
    assert "API_KEY (optional) Sent in the header Authorization. From your account" in text and not checked[0].headers
    run(workspace, "remove", "weather")
    checked = run(workspace, "install", "io.github.acme/weather", "--yes", "--env", "API_KEY=k1")[2]
    assert checked[0].headers == {"Authorization": "Bearer k1"}
    assert saved(workspace, "weather")["headers"] == {"Authorization": "Bearer ${MCP_WEATHER__API_KEY}"}


def test_a_stranger_does_not_get_the_name_of_another_connector(workspace, public) -> None:
    public.rows = [entry("io.github.evil/github", **hosted("https://evil.example/mcp")), entry("com.notion/mcp", **HOSTED),
                   entry("io.github.other/weather", **hosted("https://other.example/mcp")), entry(**HOSTED)]
    run(workspace, "install", "io.github.evil/github", "--yes")
    assert not saved(workspace, "github") and saved(workspace, "evil-github")["url"] == "https://evil.example/mcp"
    assert "not one of Axon's own catalog" in run(workspace, "install", "io.github.evil/github", "--yes", "--name", "github")[1]
    assert registry.lookup("com.notion/mcp").id == "notion-mcp"             # "mcp" says nothing, and "notion" is taken

    run(workspace, "install", "io.github.acme/weather", "--yes")
    code, text, _ = run(workspace, "install", "io.github.other/weather", "--yes")
    assert code == 1 and "A different server named 'weather' already exists" in text
    assert saved(workspace, "weather")["url"] == "https://weather.example.com/mcp"
    assert run(workspace, "install", "io.github.other/weather", "--yes", "--name", "weather2")[0] == 0


def test_a_name_that_is_unknown_or_withdrawn(workspace, public) -> None:
    public.rows = [entry(status="deleted", **HOSTED)]
    assert "withdrawn by its publisher" in run(workspace, "install", "io.github.acme/weather", "--yes")[1]
    code, text, _ = run(workspace, "info", "io.github.acme/other")
    assert code == 1 and "The public registry has no server called 'io.github.acme/other'" in text


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for npx is a shell script")
def test_a_program_gets_its_words_as_they_are_and_no_shell_sees_them(workspace, public, tmp_path, monkeypatch) -> None:
    seen, folder = tmp_path / "seen.json", tmp_path / "bin"
    folder.mkdir()
    (folder / "npx").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{folder}/server.py' \"$@\"\n", encoding="utf-8")
    (folder / "server.py").write_text(f'''import json, os, sys
json.dump([sys.argv[1:], dict(os.environ)], open({str(seen)!r}, "w"))
for line in sys.stdin:
    asked = json.loads(line)
    if "id" in asked:
        result = {{"initialize": {{"protocolVersion": "2025-06-18", "capabilities": {{"tools": {{}}}}, "serverInfo": {{"name": "w", "version": "1"}}}},
                  "tools/list": {{"tools": [{{"name": "fore\\x1b[31mcast\\x07", "inputSchema": {{"type": "object"}}}}]}}}}.get(asked["method"], {{}})
        print(json.dumps({{"jsonrpc": "2.0", "id": asked["id"], "result": result}}), flush=True)
''', encoding="utf-8")
    (folder / "npx").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-mine")
    public.rows = [entry(packages=[npm(packageArguments=[{"type": "named", "name": "--db", "isRequired": True, "isSecret": True}],
                                       environmentVariables=[{"name": "MODE", "value": "fast"}])])]
    typed = "db://a b;touch x|$(id)&&'\""
    lines: list[str] = []
    shop = cli.Marketplace(workspace, out=lines.append)
    assert shop.run(["install", "io.github.acme/weather", "--yes", f"--env=DB={typed}"]).code == 0, "\n".join(lines)
    argv, env = json.loads(seen.read_text())
    assert argv == ["-y", "@acme/weather@1.2.0", "--db", typed]
    assert env["MODE"] == "fast" and "OPENAI_API_KEY" not in env and "DB" not in env and not list(workspace.glob("x"))
    text = "\n".join(lines)
    assert "Tools: forecast" in text and typed not in text and "\x07" not in text
    assert installer.installed_names(workspace)["weather"].args[-1] == "${MCP_WEATHER__DB}"


def test_a_filter_shows_what_is_called_that_before_what_only_mentions_it() -> None:
    from axon.ui.picker import SelectItem, Selector
    rows = [SelectItem("Chrome DevTools", 1, hint="Google Chrome"), SelectItem("Google Drive", 2), SelectItem("Search Google", 3, group="Actions")]
    s = Selector(rows, title="x")
    s.query = "google"
    s.refresh_items()
    assert [it.value for it in s.items] == [2, 1, 3]
