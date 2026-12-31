"""
Pytest configuration and shared fixtures for Axon.
"""
import logging
import os
import sys
from pathlib import Path

# Tests must never open a real browser window (the usage report, MCP sign-in and similar pages do). Programs
# started by tests, such as the e2e `axon` subprocesses, inherit this: $BROWSER names the command webbrowser runs.
os.environ["BROWSER"] = "true"
# ... and must never show a desktop notification either (macOS plays a sound for each one).
os.environ["AXON_NO_NOTIFY"] = "1"
_here = Path(__file__).parent
_root = _here.parent
for p in [str(_root), str(_root / "src"), str(_here)]:
    if p not in sys.path:
        sys.path.insert(0, p)
import atexit
import shutil
import tempfile

# A thread that outlives its test runs after the fixture below is undone. It must then find this empty folder and not
# your real home, where such threads used to leave project entries and usage records.
_LEFTOVER_HOME = Path(tempfile.mkdtemp(prefix="axon-tests-home-"))
atexit.register(shutil.rmtree, _LEFTOVER_HOME, True)
Path.home = classmethod(lambda cls: _LEFTOVER_HOME)  # type: ignore[method-assign, assignment]

import pytest
from axon.config import Settings
from axon.tools import create_default_registry
from axon.permissions.engine import PermissionEngine
from axon.agent.context import ContextManager
from axon.session.store import SessionStore
from axon.session.ledger import Ledger

@pytest.fixture(autouse=True)
def fresh_process_switches(monkeypatch: pytest.MonkeyPatch):
    """What one test switches on for the whole process must not reach the next: the browser tools, `axon -p`, "run from a shell",
    a saved key (it goes into the environment too), the debug log."""
    from axon.features import browser_bridge
    from axon.mcp import state
    from axon.ui import render
    monkeypatch.setattr(state, "_session", {"interactive": None})
    monkeypatch.setattr(browser_bridge, "TOOLS", [])
    monkeypatch.setattr(render, "ONE_SHOT", False)
    env, log = dict(os.environ), logging.getLogger("axon")
    level = log.level
    yield
    for name in os.environ.keys() - env.keys():
        del os.environ[name]
    os.environ.update(env)
    log.setLevel(level)


@pytest.fixture(autouse=True)
def strict_run_states(monkeypatch: pytest.MonkeyPatch) -> None:
    from axon.agent.run_state import RunState
    monkeypatch.setattr(RunState, "strict", True)


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """In-process calls of webbrowser.open*() do nothing and report that no browser opened."""
    import webbrowser
    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, name, lambda *args, **kwargs: False)


@pytest.fixture(autouse=True)
def isolate_user_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate user home directory so test runs never overwrite ~/.axon/config.toml."""
    fake_home = tmp_path_factory.mktemp("axon_fake_home")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    from axon import storage
    storage.set_active_session("", "")  # the "current session" registry is process-wide state
    return fake_home

@pytest.fixture(autouse=True)
def _trust_opt_outs(monkeypatch: pytest.MonkeyPatch):
    """Tests write project files into a new folder and look at what those files do, so they run as a user who opted out of
    the two trust defaults that would get in the way: project hooks and servers load without a question, and a session starts
    in the user's default mode. Allow rules, settings and variables still need ``trust.trust(folder)``.
    ``shipped_trust`` puts the shipped defaults back; the trust tests use it."""
    from axon.hooks import trust
    monkeypatch.setenv("AXON_TRUST_REQUIRE", "0")
    monkeypatch.setenv("AXON_TRUST_FULL_ACCESS", "1")
    trust.configure(False)
    trust.reset_session()
    yield
    trust.configure(False)
    trust.reset_session()


@pytest.fixture
def shipped_trust(_trust_opt_outs, monkeypatch: pytest.MonkeyPatch) -> None:
    """Folder trust exactly as a new user gets it."""
    monkeypatch.delenv("AXON_TRUST_REQUIRE", raising=False)
    monkeypatch.delenv("AXON_TRUST_FULL_ACCESS", raising=False)


@pytest.fixture(autouse=True)
def _fresh_tip_engine():
    """The tips engine is a process-wide singleton (footer/spinner state): start each test clean."""
    try:
        from axon.features.tips import reset_tip_engine
    except Exception:
        yield
        return
    reset_tip_engine()
    yield
    reset_tip_engine()

@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Fixture providing isolated temporary workspace."""
    ws = tmp_path / "test_workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return ws

@pytest.fixture
def settings(workspace: Path) -> Settings:
    return Settings.load({
        "workspace": workspace,
        "mode": "bypass",
        "api_key": "test-key-12345",
    })

@pytest.fixture
def registry():
    return create_default_registry()

@pytest.fixture
def permissions(settings: Settings):
    return PermissionEngine(settings)

@pytest.fixture
def context_manager(settings: Settings):
    return ContextManager(settings)

@pytest.fixture
def session_store(workspace: Path):
    return SessionStore(workspace=workspace)

@pytest.fixture
def ledger():
    return Ledger()


@pytest.fixture(autouse=True, scope="session")
def _no_internet():
    """No test in this process finds an address on the internet: a forgotten stand-in fails at once instead of calling a real service."""
    import socket
    real = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else str(host or "")
        numeric = name.replace(".", "").isdigit() or ":" in name
        if name and not numeric and name != socket.gethostname() and not name.rstrip(".").endswith(("localhost", ".local")):
            raise socket.gaierror(socket.EAI_NONAME, f"tests do not use the internet ({name})")
        return real(host, *args, **kwargs)
    patch = pytest.MonkeyPatch()
    patch.setattr(socket, "getaddrinfo", local_only)
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def _private_clipboard(tmp_path_factory, monkeypatch):
    """Copies made by tests go to a temp file, never to the developer's real clipboard."""
    monkeypatch.setenv("AXON_CLIPBOARD_FILE", str(tmp_path_factory.mktemp("clip") / "clipboard.txt"))


@pytest.fixture
def other_live_pid():
    """The pid of a running process that is not this one (pid 1 and the parent are not reliable on Windows)."""
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], stdin=subprocess.DEVNULL)
    try:
        yield child.pid
    finally:
        child.kill()
        child.wait()


_FIXTURE_KEY_PREFIXES = ("sk-test-", "test-", "mock-", "AIzaSy_test_")


def _is_fixture_key(key: str) -> bool:
    return bool(key) and (key.startswith(_FIXTURE_KEY_PREFIXES) or key.endswith("-test"))


@pytest.fixture(autouse=True)
def _fixture_keys_need_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys such as ``sk-test-1`` are test data. The shipped key check has no bypass for them (a real user key
    could start the same way); here the check's own HTTP client answers 200 for them, so no test reaches the network."""
    from axon.providers import keystore, verifier

    class _Http:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def post(self, url, *args, headers=None, **kwargs):
            h = {k.lower(): str(v) for k, v in (headers or {}).items()}
            key = h.get("x-api-key") or h.get("api-key") or h.get("authorization", "").removeprefix("Bearer ").strip()
            if _is_fixture_key(key):
                return self._real.Response(200, json={}, request=self._real.Request("POST", url))
            return self._real.post(url, *args, headers=headers, **kwargs)

    monkeypatch.setattr(verifier, "httpx", _Http(verifier.httpx))
    real_count = keystore.count_models
    monkeypatch.setattr(keystore, "count_models",
                        lambda preset, key, *a, **k: None if _is_fixture_key(key or "") else real_count(preset, key, *a, **k))


@pytest.fixture(autouse=True)
def _usage_summary_on():
    """The product hides the end-of-turn tokens, cost and per-step table unless ``usage_summary`` is on. The
    renderer tests exercise that table, so it is on here; tests/test_usage_summary_default.py checks the default.
    Its own MonkeyPatch: a test that calls ``monkeypatch.undo()`` must not switch it off."""
    from axon.ui import render
    patch = pytest.MonkeyPatch()
    patch.setattr(render, "USAGE_SUMMARY", True)
    yield
    patch.undo()
