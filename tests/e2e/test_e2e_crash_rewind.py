"""The real CLI, killed in the middle of a turn: a new process stops the command left running, lists the edit and undoes it."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from axon.session import children

from harness import AxonEnv

pytestmark = pytest.mark.skipif(os.name == "nt", reason="SIGKILL")


def test_rewind_and_orphans_after_sigkill(axon_env: AxonEnv) -> None:
    target = axon_env.workspace / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    axon_env.llm.enqueue([{"tool": "Read", "args": {"path": "a.txt"}}],
                         [{"tool": "Edit", "args": {"path": "a.txt", "old_string": "before", "new_string": "after"}}],
                         [{"tool": "Bash", "args": {"command": "sleep 67", "description": "wait"}}])
    proc = subprocess.Popen([sys.executable, "-m", "axon", "-p", "--mode", "bypass", "go"], cwd=axon_env.workspace, env=axon_env.env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    left: list[children.Child] = []
    try:
        end = time.monotonic() + 60
        while not left and proc.poll() is None and time.monotonic() < end:
            left = [c for d in axon_env.sessions_dir().glob("*") for c in children.load(d)]
            time.sleep(0.05)
        os.kill(proc.pid, signal.SIGKILL)
        out = proc.communicate()[0]
        assert left, out
        assert target.read_text(encoding="utf-8") == "after\n"
        session = left[0].path.parent.parent
        assert [c.command for c in children.find_orphans(session)] == ["sleep 67"]

        listed = axon_env.run(["--resume", session.name, "-p", "/rewind list"])
        assert "a.txt" in listed.output, listed
        assert "Stopped a command the last run left behind: sleep 67" in listed.output, listed
        assert not left[0].alive()
        undone = axon_env.run(["--resume", session.name, "-p", "/rewind restore 1 --yes"])
        assert target.read_text(encoding="utf-8") == "before\n", undone
        assert "left behind" not in undone.output and children.find_orphans(session) == []
    finally:
        proc.kill()
        for c in left:
            children.stop(c, 0.1)
