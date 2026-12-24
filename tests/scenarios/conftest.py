"""End-to-end scenarios of the owner's assignment (section 20, section 28.17 A-G, mobile continuity), against the real program
and a fake model. The harnesses are those of tests/e2e, tests/web_e2e and tests/browser_e2e."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parents[1]
for _p in (_TESTS / "e2e", _TESTS / "web_e2e", _TESTS / "browser_e2e", _TESTS, Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _fixtures(folder: str, *names: str) -> None:
    spec = importlib.util.spec_from_file_location(f"{folder}_fixtures", _TESTS / folder / "conftest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    globals().update({n: getattr(module, n) for n in names})


_fixtures("e2e", "fake_llm", "axon_env", "axon_git_env")
_fixtures("browser_e2e", "chrome", "world")
_fixtures("web_e2e", "browser")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "e2e: end-to-end test running the real axon CLI against a fake LLM server")


@pytest.fixture
def svc(axon_env, monkeypatch):
    """A real background service in its own process, with this test's home. Stopped (or killed) afterwards."""
    from rig import Service
    for k, v in axon_env.env.items():
        if k.startswith(("AXON_", "HOME")):
            monkeypatch.setenv(k, v)
    s = Service(axon_env)
    try:
        yield s
    finally:
        s.close()
