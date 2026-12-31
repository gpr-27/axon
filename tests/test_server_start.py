"""Several requests may be a server's first at the same time, each on a thread of its own."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
SERVERS = {
    "page": "from axon.features.dashboard import DashServer; s = DashServer(0, ws)",
    "browser": "from axon.features.browser_bridge import BridgeServer; s = BridgeServer(('127.0.0.1', 0), 't')",
    "api": "from axon.features.server import AxonServer; s = AxonServer(('127.0.0.1', 0), 't')",
}


@pytest.mark.parametrize("server", SERVERS)
def test_a_server_has_loaded_the_packages_that_load_their_own_modules(tmp_path, monkeypatch, server) -> None:
    """A thread that imports such a package and one that imports a module of it wait for each other otherwise, and the first
    message was answered with "failed to start agent: 'axon.skills'"."""
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "axon"))
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    names = [p.parent.name for p in (SRC / "axon").glob("*/__init__.py") if any(
        line.startswith((f"from axon.{p.parent.name}.", f"import axon.{p.parent.name}.")) for line in p.read_text(encoding="utf-8").splitlines())]
    assert "skills" in names and "tools" in names
    code = f"import sys, pathlib; ws = pathlib.Path({str(tmp_path)!r}); {SERVERS[server]}; print([n for n in {names!r} if 'axon.' + n not in sys.modules]); s.server_close()"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert out.stdout.strip() == "[]", out.stdout + out.stderr[-800:]
