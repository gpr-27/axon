"""AG13: repository hooks run by the Git tool see no API key, and Esc stops git and what it started."""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import threading
import time

import pytest

from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.tools.base import ToolContext
from axon.tools.git_tool import GitTool

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("git"), reason="needs git and POSIX hooks")


@pytest.fixture
def ctx(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "core.hooksPath", str(tmp_path / ".git" / "hooks"))
    (tmp_path / "a.txt").write_text("a\n")
    git("add", "a.txt")
    return ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))


def _hook(ctx, body):
    hook = ctx.workspace / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n" + body)
    hook.chmod(0o755)


def test_a_hook_sees_no_api_key(ctx, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    _hook(ctx, 'echo "key=${ANTHROPIC_API_KEY:-none}" > seen.txt\n')
    GitTool().run({"subcommand": "commit", "args": ["-m", "x"]}, ctx)
    assert (ctx.workspace / "seen.txt").read_text() == "key=none\n"


def test_esc_stops_a_long_hook_and_its_children(ctx):
    _hook(ctx, "sleep 60 &\necho $! > child.pid\nwait\n")
    pid_file = ctx.workspace / "child.pid"
    raised: list[type] = []

    def run():
        try:
            GitTool().run({"subcommand": "commit", "args": ["-m", "x"]}, ctx)
        except BaseException as e:
            raised.append(type(e))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 20
    while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    child = int(pid_file.read_text())
    started = time.monotonic()
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(worker.ident), ctypes.py_object(KeyboardInterrupt))  # what Esc does
    worker.join(10)
    assert raised == [KeyboardInterrupt] and time.monotonic() - started < 5
    for _ in range(100):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(child, 9)
    pytest.fail("the hook's child process outlived the call")
