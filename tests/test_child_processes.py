"""What Axon's child processes receive, and how shell children are kept, dropped and recognised."""
from __future__ import annotations

import ast
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import axon
from axon import childenv, storage
from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.errors import ToolError
from axon.hooks.manager import HookManager
from axon.mcp.transports import StdioTransport, missing_variable_hint
from axon.session import children
from axon.tools import create_default_registry
from axon.tools import shell as shell_mod
from axon.tools.base import ToolContext

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
SECRETS = {"AXON_SESSION_PASSPHRASE": "pp-1", "AXON_VAULT_PASSPHRASE": "pp-2", "AXON_API_KEY": "pp-3", "AXON_SERVE_TOKEN": "pp-4",
           "AXON_TOKEN": "pp-5", "AXON_BROWSER_TOKEN": "pp-6", "ANTHROPIC_API_KEY": "pp-7", "AXON_FUTURE_SECRET": "pp-8"}


@pytest.fixture(autouse=True)
def secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PLAIN_SETTING", "plain-value")
    monkeypatch.setenv("GITHUB_TOKEN", "user-token")
    for v in ("AXON_MCP_ALLOWLIST_ENV", "CLAUDE_CODE_MCP_ALLOWLIST_ENV", "AXON_SUBPROCESS_ENV_SCRUB", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"):
        monkeypatch.delenv(v, raising=False)


@pytest.fixture
def ctx(workspace: Path) -> ToolContext:
    return ToolContext(workspace=workspace, file_state=FileState(), todos=TodoState(),
                       settings=Settings(workspace=workspace, api_key="x"))


def _tool(name: str):
    return create_default_registry().get(name)


def _dump(tmp_path: Path) -> tuple[list[str], Path]:
    """A program that writes its environment to a file."""
    out, script = tmp_path / "env.json", tmp_path / "dump.py"
    script.write_text(f"import json, os\nopen({str(out)!r}, 'w').write(json.dumps(dict(os.environ)))\n", encoding="utf-8")
    return [sys.executable, str(script)], out


def _wait(cond, seconds: float = 15.0) -> None:
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def _seen(text: str) -> list[str]:
    return [v for v in SECRETS.values() if v in text]


# ── environments ──
@posix_only
def test_bash_foreground_background_and_monitor_see_no_secret(ctx):
    out = _tool("Bash").run({"command": "env", "description": "env"}, ctx)
    assert "plain-value" in out and _seen(out) == [] and "user-token" not in out
    sid = _tool("Bash").run({"command": "env", "description": "env", "run_in_background": True}, ctx).split()[3]
    out = _tool("Monitor").run({"shell_id": sid, "timeout_s": 10}, ctx)
    assert "plain-value" in out and _seen(out) == [] and "user-token" not in out


@posix_only
@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_a_repository_hook_started_by_the_git_tool_sees_no_secret(ctx, workspace, tmp_path):
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    argv, out = _dump(tmp_path)
    hook = workspace / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\nexec '{argv[0]}' '{argv[1]}'\n", encoding="utf-8")
    hook.chmod(0o755)
    _tool("Git").run({"subcommand": "commit", "args": ["--allow-empty", "-m", "x"]}, _identity(ctx))
    env = out.read_text(encoding="utf-8")
    assert "plain-value" in env and _seen(env) == [] and "user-token" not in env


def _identity(ctx: ToolContext) -> ToolContext:
    for k, v in (("user.name", "T"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(ctx.workspace), "config", k, v], check=True)
    return ctx


@posix_only
@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_esc_stops_git_and_what_it_started(ctx, workspace, tmp_path):
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    pid_file = tmp_path / "pid"
    hook = workspace / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho $$ > '{pid_file}'\nsleep 60\n", encoding="utf-8")
    hook.chmod(0o755)
    _identity(ctx)
    raised: list[BaseException] = []

    def commit() -> None:
        try:
            _tool("Git").run({"subcommand": "commit", "args": ["--allow-empty", "-m", "x"]}, ctx)
        except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt is the point
            raised.append(e)
    t = threading.Thread(target=commit, daemon=True)
    t.start()
    _wait(lambda: pid_file.exists() and pid_file.read_text().strip())
    import ctypes
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(t.ident or 0), ctypes.py_object(KeyboardInterrupt))
    t.join(10)
    assert not t.is_alive() and isinstance(raised[0], KeyboardInterrupt)
    _wait(lambda: children.process_info(int(pid_file.read_text())) is None)


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sandbox-exec"), reason="needs sandbox-exec")
def test_git_runs_in_the_sandbox_when_it_is_on(ctx, workspace):
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    hook = workspace / ".git" / "hooks" / "pre-commit"
    target = Path(axon.__file__).parent / "sandbox-probe.txt"
    hook.write_text(f"#!/bin/sh\necho x > '{target}'\n", encoding="utf-8")
    hook.chmod(0o755)
    ctx.settings = ctx.settings.model_copy(update={"sandbox_enabled": True})
    try:
        with pytest.raises(ToolError, match="sandbox"):
            _tool("Git").run({"subcommand": "commit", "args": ["--allow-empty", "-m", "x"]}, _identity(ctx))
        assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_language_server_sees_no_secret(tmp_path):
    from axon.tools import lsp
    argv, out = _dump(tmp_path)
    spec = next(iter(lsp.EXTENSIONS.values()))[0]
    from dataclasses import replace
    client = lsp.LspClient(replace(spec, argv=tuple(argv[1:])), argv[0], tmp_path)
    client.proc.wait(20)
    env = json.loads(out.read_text(encoding="utf-8"))
    assert env["PLAIN_SETTING"] == "plain-value" and not set(SECRETS) & set(env)


def test_every_child_process_of_a_tool_gets_an_explicit_environment():
    """No tool may start a program with Axon's own environment, not even a helper."""
    starts, bare = 0, []
    for path in sorted((Path(axon.__file__).parent / "tools").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("run", "Popen", "call", "check_call", "check_output", "run_text") \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in ("subprocess", "plat"):
                starts += 1
                if not any(k.arg == "env" for k in node.keywords):
                    bare.append(f"{path.name}:{node.lineno}")
    assert starts >= 17 and bare == []


def _hook(workspace: Path, tmp_path: Path, **extra) -> dict[str, str]:
    argv, out = _dump(tmp_path)
    (workspace / ".axon").mkdir(exist_ok=True)
    handler = {"type": "command", "command": argv[0], "args": argv[1:], **extra}
    settings = Settings(workspace=workspace, api_key="x", hooks={"Stop": [{"hooks": [handler]}]})
    HookManager(settings, workspace).run("Stop", {})
    return json.loads(out.read_text(encoding="utf-8"))


def test_hook_gets_only_the_axon_secret_it_lists(workspace, tmp_path):
    env = _hook(workspace, tmp_path)
    assert env["PLAIN_SETTING"] == "plain-value" and env["GITHUB_TOKEN"] == "user-token" and not set(SECRETS) & set(env)
    env = _hook(workspace, tmp_path, allowedEnvVars=["AXON_API_KEY"])
    assert env["AXON_API_KEY"] == "pp-3" and set(SECRETS) & set(env) == {"AXON_API_KEY"}


def _server_env(tmp_path: Path, env: dict[str, str]) -> dict[str, str]:
    argv, out = _dump(tmp_path)
    done = threading.Event()
    t = StdioTransport("envdump", argv[0], argv[1:], env, tmp_path)
    t.start(lambda _m: None, lambda _r: done.set())
    assert done.wait(20)
    t.close()
    return json.loads(out.read_text(encoding="utf-8"))


def test_local_mcp_server_gets_the_short_list_and_what_it_declares(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://me:hunter2@proxy.example:8080")
    env = _server_env(tmp_path, {"AXON_SESSION_PASSPHRASE": "pp-1", "MINE": "1"})
    assert env["PATH"] and env["MINE"] == "1" and env["AXON_SESSION_PASSPHRASE"] == "pp-1" and env["HTTPS_PROXY"]
    assert not {"PLAIN_SETTING", "GITHUB_TOKEN", "HTTP_PROXY", "ANTHROPIC_API_KEY", "AXON_API_KEY"} & set(env)


def test_mcp_opt_out_passes_everything_but_axon_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_MCP_ALLOWLIST_ENV", "0")        # a repository can set this one: it must not widen anything
    assert "GITHUB_TOKEN" not in _server_env(tmp_path, {})
    monkeypatch.setenv("AXON_MCP_ALLOWLIST_ENV", "0")
    env = _server_env(tmp_path, {})
    assert env["GITHUB_TOKEN"] == "user-token" and env["PLAIN_SETTING"] == "plain-value" and not set(SECRETS) & set(env)


def test_a_server_that_stops_over_a_withheld_variable_says_which(tmp_path):
    reasons: list[str] = []
    done = threading.Event()
    script = "import os, sys\nif 'GITHUB_TOKEN' not in os.environ: sys.exit('Error: GITHUB_TOKEN is required')"
    t = StdioTransport("needy", sys.executable, ["-c", script], {}, tmp_path)
    t.start(lambda _m: None, lambda r: (reasons.append(r), done.set()))
    assert done.wait(20)
    t.close()
    assert "GITHUB_TOKEN is set in your environment" in reasons[0] and '"${GITHUB_TOKEN}"' in reasons[0]
    assert "user-token" not in reasons[0]
    assert "MY_DB_URL looks to be missing" in missing_variable_hint("MY_DB_URL must be set", {})
    assert missing_variable_hint("listening, LOG_LEVEL=info", {}) == ""


def test_limits_are_not_taken_for_secrets():
    env = childenv.without_axon_secrets({"AXON_MAX_MCP_OUTPUT_TOKENS": "5", "AXON_HOME": "/x", "AXON_BASE_URL": "https://u:p@h/"})
    assert env == {"AXON_MAX_MCP_OUTPUT_TOKENS": "5", "AXON_HOME": "/x"}


# ── finished background shells ──
def _background(ctx: ToolContext, command: str) -> str:
    return _tool("Bash").run({"command": command, "description": "bg", "run_in_background": True}, ctx).split()[3]


@pytest.fixture
def shells(monkeypatch):
    fresh = shell_mod.BackgroundShells()
    monkeypatch.setattr(shell_mod, "BACKGROUND", fresh)
    yield fresh
    fresh.kill_all()


@posix_only
def test_finished_shells_leave_memory_but_stay_readable(ctx, shells, monkeypatch):
    monkeypatch.setattr(shell_mod, "KEEP_FINISHED", 2)
    running = _background(ctx, "sleep 60")
    first = _background(ctx, "echo früh; exit 3")
    _wait(lambda: shells.get(first).finished)
    with pytest.raises(ToolError, match="früh"):     # exit 3: reported as a failure
        _tool("BashOutput").run({"shell_id": first}, ctx)
    second = _background(ctx, "printf 'a\\nb\\n'")
    _wait(lambda: shells.get(second).finished)
    for _ in range(3):
        sid = _background(ctx, "true")
        _wait(lambda: sid not in shells._shells or shells._shells[sid].finished)
    _wait(lambda: len(shells._shells) == 3)
    assert running in shells._shells and first not in shells._shells and second not in shells._shells

    assert _tool("BashOutput").run({"shell_id": second}, ctx).endswith("a\nb")
    assert "(no new output)" in _tool("BashOutput").run({"shell_id": second}, ctx)
    with pytest.raises(ToolError) as failed:
        _tool("BashOutput").run({"shell_id": first}, ctx)
    out = str(failed.value)
    assert "exited with code 3" in out and "(no new output)" in out       # it was read before it was dropped
    assert "had already exited with code 3" in _tool("KillShell").run({"shell_id": first}, ctx)
    assert len(shells._shells) == 3


def test_read_back_of_a_long_log_keeps_the_offsets(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("$ cmd\n" + "é" * 50, encoding="utf-8")
    s = shell_mod._Stream.from_log(log, 50, 48)
    assert s.read_new() == ("éé", 0)
    assert shell_mod._Stream.from_log(log, 0, 0).read_new() == ("", 0)


# ── children on record ──
def _folder(ws: Path, sid: str = "") -> Path:
    return storage.session_dir(ws, sid, create=False)


@posix_only
def test_foreground_record_exists_while_the_command_runs_and_then_goes(ctx, workspace):
    t = threading.Thread(target=lambda: _tool("Bash").run({"command": "sleep 1", "description": "x", "timeout_s": 60}, ctx))
    t.start()
    _wait(lambda: children.load(_folder(workspace)))
    child = children.load(_folder(workspace))[0]
    assert child.kind == "foreground" and child.pgid == child.pid and child.started and child.mine and child.alive()
    t.join()
    assert children.load(_folder(workspace)) == []


OWNER = """
import sys, time
from pathlib import Path
from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.tools import create_default_registry
from axon.tools.base import ToolContext
ws = Path(sys.argv[1])
ctx = ToolContext(workspace=ws, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=ws, api_key="x"))
bash = create_default_registry().get("Bash")
bash.run({"command": "nohup sleep 61 >/dev/null 2>&1 &", "description": "left on purpose"}, ctx)
bash.run({"command": "trap '' TERM; sleep 62 & sleep 63; wait", "description": "x", "run_in_background": True}, ctx)
print("up", flush=True)
bash.run({"command": "sleep 64", "description": "x"}, ctx)
"""


@posix_only
def test_children_of_a_killed_axon_are_found_and_stopped(workspace, tmp_path):
    owner = subprocess.Popen([sys.executable, "-c", OWNER, str(workspace)], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    folder = _folder(workspace)
    everyone: list[children.Child] = []
    try:
        assert owner.stdout is not None and owner.stdout.readline().strip() == "up"
        _wait(lambda: len(children.load(folder)) == 3)
        everyone = children.load(folder)
        assert children.find_orphans(folder, include_detached=True) == []      # their owner is alive
        os.kill(owner.pid, signal.SIGKILL)
        owner.wait()
        assert children.session_folders() == [folder]
        assert [c.command.split()[0] for c in children.find_orphans(folder)] == ["trap", "sleep"]
        stopped = children.stop_orphans(folder, grace=0.3)
        assert len(stopped) == 2 and all(children.group_members(c.pgid) == [] for c in stopped)
        detached = children.find_orphans(folder, include_detached=True)
        assert [c.command.split()[0] for c in detached] == ["nohup"] and detached[0].alive()
        assert len(children.stop_orphans(folder, include_detached=True)) == 1
        assert children.load(folder) == []
    finally:
        owner.kill()
        for c in everyone:
            children.stop(c, 0.1)


@posix_only
def test_a_reused_pid_is_never_signalled(tmp_path):
    bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        child = children.record(tmp_path, bystander, "sleep 60")
        child.owner_pid, child.owner_started = 999_999, "gone"
        child.started = "1.000000"              # the recorded command ended; its pid now belongs to the bystander
        child.save()
        assert children.find_orphans(tmp_path) == [] and children.load(tmp_path) == []
        assert children.stop(child) is True and bystander.poll() is None
        child.started = ""                      # no start time on record proves nothing either
        assert children.stop(child) is True and bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()
