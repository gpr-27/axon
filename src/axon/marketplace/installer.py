"""
Install, remove and switch MCP connectors from the marketplace.

An install writes the server into the normal MCP config (through ``axon.mcp.config``) and connects once as a
health check. Only then are the values you typed saved: API keys in the owner-only ``~/.axon/.env`` file, the
secret of an OAuth client in the owner-only sign-in store. If the check fails, everything goes back to what it was
and nothing you typed is kept, unless the caller asked to keep it.
"""
from __future__ import annotations

import json
import os
from axon import platform
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from axon.marketplace import shared_sign_in
from axon.marketplace.catalog import Connector, EnvVar
from axon.mcp import health as mcp_health
from axon.mcp.config import MCPConfig, ServerSpec, missing_vars, normalize_scope, valid_server_name
from axon.mcp.oauth import TokenStore, drop_other_client, endpoint_key, sign_in_missing
from axon.mcp.state import login_command

DEFAULT_CHECK_TIMEOUT = 20.0
# After the connection timeout we wait a little longer before giving up on the worker thread.
THREAD_GRACE_SECONDS = 5.0


@dataclass
class HealthResult:
    """What the health check saw: a status string, an error text and the tool names."""
    status: str
    error: str = ""
    tools: list[str] = field(default_factory=list)


@dataclass
class InstallResult:
    ok: bool
    message: str
    name: str = ""
    path: Path | None = None
    tools: list[str] = field(default_factory=list)
    already_installed: bool = False
    needs_login: bool = False
    shared: bool = False      # it uses the sign-in of another connector, so none was asked for
    rolled_back: bool = False
    saved_env: list[str] = field(default_factory=list)
    changes: "Changes | None" = None      # set when a failed install was kept: ``undo()`` takes it back


class Changes:
    """What an install changed, so that it can be taken back in reverse order."""

    def __init__(self) -> None:
        self._undo: list[Callable[[], object]] = []

    def then(self, undo: Callable[[], object]) -> None:
        self._undo.append(undo)

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


HealthCheck = Callable[[ServerSpec, Path, float], HealthResult]
SecretPrompt = Callable[[EnvVar], str]


# ─── Building the config entry ───────────────────────────────────────────────

def build_server_dict(entry: Connector, provided_env: list[str], values: dict[str, str] | None = None) -> dict:
    """Make the mcp.json entry for a connector. Secrets are written as ${VAR} references; the ID of your own OAuth
    client (in ``values``) is not a secret and is written as it is, its secret is not written at all."""
    left_out = [v.reference for v in entry.env_vars if not v.required and v.name not in provided_env]

    def complete(texts: dict[str, str]) -> dict[str, str]:       # without what needs a value you did not give
        return {name: text for name, text in texts.items() if not any(ref in text for ref in left_out)}
    origin = {"registry": entry.registry} if entry.registry else {}
    if entry.remote:
        raw: dict = {"type": entry.transport, "url": entry.url, **origin}
        headers = complete(entry.headers)
        if headers:
            raw["headers"] = headers
        oauth = dict(entry.setup.oauth) if entry.setup else {}
        for var in entry.env_vars:
            if var.target == "client_id" and (values or {}).get(var.name):
                oauth["clientId"] = values[var.name]
        if oauth:
            raw["oauth"] = oauth
        return raw
    raw = {"command": entry.command, "args": list(entry.args), **origin}
    env = complete(entry.env)
    elsewhere = " ".join([*entry.args, *entry.env.values()])
    for var in entry.env_vars:
        if var.name in provided_env and var.reference not in elsewhere:
            env[var.name] = var.reference
    if env:
        raw["env"] = env
    return raw


def custom_connector(name: str, target: str, transport: str = "") -> Connector:
    """Build a connector from what the user typed in 'Add custom': a URL or a command line."""
    target = target.strip()
    if target.lower().startswith(("http://", "https://")):
        kind = transport or "http"
        return Connector(id=name, name=name, publisher="custom", description="Custom connector",
                         category="Custom", transport=kind, auth="none", docs_url="https://modelcontextprotocol.io",
                         url=target)
    words = platform.split_words(target)
    if not words:
        raise ValueError("Give a URL (https://...) or a command to run.")
    return Connector(id=name, name=name, publisher="custom", description="Custom connector",
                     category="Custom", transport="stdio", auth="none", docs_url="https://modelcontextprotocol.io",
                     command=words[0], args=words[1:])


# ─── Secrets ─────────────────────────────────────────────────────────────────

def known_value(var: EnvVar, given: dict[str, str], workspace: Path | None = None) -> str:
    """Look for a value: given explicitly, in the environment, in ~/.axon/.env, or (for an OAuth client, with a
    ``workspace``) entered before for another connector of the same provider."""
    if given.get(var.name):
        return given[var.name]
    if var.stored:              # a server of the public registry gets what you give it, not what you have for others
        return ""
    if var.target != "env" and workspace is not None and not os.environ.get(var.name):
        shared = _shared_client(var, workspace)
        if shared:
            return shared
    if os.environ.get(var.name):
        return os.environ[var.name]
    try:
        from axon.commands.common import lookup_key
        return lookup_key(var.name)
    except Exception:  # noqa: BLE001 - the key store is a convenience, never a reason to crash
        return ""


def _client_store(spec: ServerSpec) -> tuple[TokenStore, str]:
    return TokenStore(), endpoint_key(spec)


def _shared_client(var: EnvVar, workspace: Path) -> str:
    """One Google OAuth client serves every Google connector: find the value in one that is installed."""
    from axon.marketplace import catalog
    installed = installed_names(workspace)
    for entry in catalog.load_connectors():
        spec = installed.get(entry.id)
        if spec is None or spec.url != entry.url or not spec.oauth.get("clientId") or var.name not in (v.name for v in entry.env_vars) \
                or spec.approval != "approved":         # a project's file does not choose the client you sign in with
            continue
        if var.target == "client_id":
            return str(spec.oauth["clientId"])
        store, key = _client_store(spec)
        client = store.get(key).get("client") or {}
        if client.get("client_secret") and client.get("client_id") in ("", spec.oauth["clientId"]):
            return str(client["client_secret"])
    return ""


def client_target(name: str, var: str) -> str:
    """'client_id' or 'client_secret' when ``var`` is that value of the catalog connector ``name``, else ''."""
    from axon.marketplace import catalog
    entry = catalog.find_entry(catalog.load_connectors(), name)
    hit = next((v for v in entry.env_vars if v.name == var), None) if entry else None
    return hit.target if hit and hit.target != "env" else ""


def save_client_secret(spec: ServerSpec, secret: str) -> Callable[[], object]:
    """Keep the secret of your own OAuth client in the owner-only sign-in store. Returns how to take it back."""
    from axon.mcp.oauth import store_client_secret
    store, key = _client_store(spec)
    undo = store.undo(key)
    store_client_secret(spec, secret)
    return undo


def read_client_file(text: str) -> tuple[str, str]:
    """The ID and secret from the JSON file Google offers when you create an OAuth client. The file is only read.
    Raises ValueError with a text for the user."""
    path = Path(os.path.expanduser(text))
    if not path.is_file():                      # a file dragged into a terminal comes quoted, or with "\\ " for a space
        try:
            words = platform.split_words(text)
        except ValueError:
            words = []
        path = Path(os.path.expanduser(words[0])) if len(words) == 1 else path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise ValueError(f"Cannot read {path}. Check the path of the JSON file you downloaded.") from None
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    if "web" in data and "installed" not in data:
        raise ValueError(f"{path.name} is for a client of type Web application. Create one of type Desktop app and use its file.")
    client = data.get("installed") if isinstance(data.get("installed"), dict) else {}
    found = client.get("client_id"), client.get("client_secret")
    if not all(isinstance(v, str) and v for v in found):
        raise ValueError(f"{path.name} is not the file of an OAuth client. Download it again from Google Cloud (client_secret_....json).")
    return found


def is_client_file(var: EnvVar, value: str) -> bool:
    """Was a path typed where the client ID belongs?"""
    return var.target == "client_id" and value.strip("'\" ").lower().endswith(".json")


def collect_env(entry: Connector, given: dict[str, str],
                prompt: SecretPrompt | None, workspace: Path | None = None) -> tuple[dict[str, str], list[str], list[str]]:
    """Gather values for the connector's variables. The path of the provider's JSON file may stand for an OAuth client.
    Returns (values, names still missing, names that are new and should be saved)."""
    given = dict(given)
    values: dict[str, str] = {}
    missing: list[str] = []
    fresh: list[str] = []
    for var in entry.env_vars:
        value = known_value(var, given, workspace)
        if value and given.get(var.name):
            fresh.append(var.name)
        if not value and prompt is not None:
            value = prompt(var).strip()
            if value:
                fresh.append(var.name)
        if value and is_client_file(var, value):
            value, secret = read_client_file(value)
            given.update({v.name: secret for v in entry.env_vars if v.target == "client_secret"})
        if value:
            values[var.name] = value
        elif var.required:
            missing.append(var.name)
    return values, missing, fresh


def save_secrets(values: dict[str, str], fresh: list[str]) -> list[str]:
    """Write new values to ~/.axon/.env (owner-only) and export them for this process.
    Values that were already stored or exported are not written again."""
    from axon.providers.keystore import set_env_value, user_env_path
    saved = []
    for name, value in values.items():
        os.environ[name] = value
        if name in fresh:
            set_env_value(user_env_path(), name, value)
            saved.append(name)
    return saved


def _env_file_state(names: list[str]) -> Callable[[], None]:
    """How to put these variables of ~/.axon/.env back to what they are now."""
    from axon.commands.common import read_env_file
    from axon.providers.keystore import remove_env_value, set_env_value, user_env_path
    path, existed = user_env_path(), user_env_path().exists()
    before = read_env_file()

    def restore() -> None:
        for name in names:
            if before.get(name):
                set_env_value(path, name, before[name])
            else:
                remove_env_value(path, name)
        if not existed and path.exists() and not path.read_text(encoding="utf-8").strip():
            path.unlink()
    return restore


def _export_for_check(values: dict[str, str]) -> Callable[[], None]:
    """Put the values in this process's environment, where ``${NAME}`` in the config reads them. Returns the undo."""
    before = {name: os.environ.get(name) for name in values}
    os.environ.update(values)

    def restore() -> None:
        for name, old in before.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
    return restore


# ─── Health check ────────────────────────────────────────────────────────────

def check_server(spec: ServerSpec, workspace: Path, timeout: float) -> HealthResult:
    """Connect once and list tools. Never hangs: the work runs in a thread with a hard deadline."""
    box: dict[str, HealthResult] = {}

    def work() -> None:
        box["result"] = _connect_and_list(spec, workspace, timeout)

    thread = threading.Thread(target=work, name="marketplace-health", daemon=True)
    thread.start()
    thread.join(timeout + THREAD_GRACE_SECONDS)
    if "result" in box:
        return box["result"]
    return HealthResult("failed", f"Timed out after {timeout:.0f}s waiting for the server to respond.")


def _connect_and_list(spec: ServerSpec, workspace: Path, timeout: float) -> HealthResult:
    from axon.mcp.bridge import MCPToolBridge
    from axon.ui.approve import _clean
    bridge = MCPToolBridge(workspace)
    try:
        conn = bridge.connect_server(spec, timeout=timeout)
        names = [_clean(t.get("name", "")) for t in conn.tools]             # the server chose them, and they are printed
        refused = shared_sign_in.test_call(conn) if conn.connected else ""
        return HealthResult(conn.status, _clean(conn.error or refused), names)      # a refused call may have changed the status
    except Exception as e:  # noqa: BLE001 - report any failure as text
        return HealthResult("failed", _clean(f"{type(e).__name__}: {e}"))
    finally:
        bridge.disconnect_all(timeout=3.0)


def friendly_error(entry: Connector, health: HealthResult) -> str:
    """Turn a failed health check into a message that says what to do next."""
    reason = health.error or health.status
    if entry.remote:
        return f"Could not reach {entry.url}: {reason}. Check your network and that the URL is still current."
    return (f"The server '{entry.command}' did not start: {reason}. "
            f"Make sure '{entry.command}' is installed and on your PATH.")


# ─── Install / remove / toggle ───────────────────────────────────────────────

def installed_names(workspace: Path) -> dict[str, ServerSpec]:
    """Every configured MCP server by name (user, project and local scopes)."""
    return MCPConfig(workspace).load_specs()


def same_server(existing: ServerSpec, entry: Connector) -> bool:
    return existing.endpoint_key() == ServerSpec.from_dict(entry.id, build_server_dict(entry, [])).endpoint_key()


def install_connector(entry: Connector, workspace: Path, *, scope: str = "user", name: str = "",
                      env: dict[str, str] | None = None, prompt: SecretPrompt | None = None,
                      keep: bool = False, check: bool = True, timeout: float = DEFAULT_CHECK_TIMEOUT,
                      health_check: HealthCheck = check_server) -> InstallResult:
    """Install one connector. Safe to run twice: a second run reports 'already installed'."""
    name = name or entry.id
    if not valid_server_name(name):
        return InstallResult(False, f"'{name}' is not a valid server name (letters, digits, - and _).", name)
    try:
        scope = normalize_scope(scope)
    except ValueError as e:
        return InstallResult(False, str(e), name)

    given = dict(env or {})
    config = MCPConfig(workspace)
    client_vars = [v for v in entry.env_vars if v.target != "env"]
    existing = config.load_specs().get(name)
    adding_client = False
    if existing is not None:
        if not same_server(existing, entry):
            if entry.registry and entry.registry == existing.registry:
                return InstallResult(False, f"'{name}' is already installed in another version. To change it, remove it first: "
                                            f"/marketplace remove {name}", name)
            return InstallResult(False, f"A different server named '{name}' already exists. "
                                        f"Use --name to pick another name or remove it first.", name)
        # installed before Axon asked for the OAuth client, or a new client was given now: add it to that copy
        adding_client = bool(client_vars) and entry.usable and existing.scope in ("user", "project", "local") and (
            not existing.oauth.get("clientId") or any(given.get(v.name) for v in client_vars))
        if not adding_client:
            message = f"'{name}' is already installed ({existing.scope} scope)."
            return InstallResult(True, message if entry.usable else f"{message} {entry.setup.reason}", name, already_installed=True)
        scope = existing.scope
    if not entry.usable:
        return InstallResult(False, f"{entry.name} cannot be used from Axon yet. {entry.setup.reason} More: {entry.setup.docs_url}", name)

    try:
        values, missing, fresh = collect_env(entry, given, prompt, workspace)
    except ValueError as e:
        return InstallResult(False, str(e), name)
    if missing:
        hint = "Pass them with --env NAME=VALUE" + ("." if entry.registry else " or export them first.")
        return InstallResult(False, f"Missing required value(s): {', '.join(missing)}. {hint}", name)

    raw = build_server_dict(entry, list(values), values)
    before = next((r for sc, _path, r in config.definitions(name) if sc == scope), None)
    if adding_client and before is not None:
        raw = {**before, "oauth": {**raw["oauth"], **(before.get("oauth") or {}), "clientId": raw["oauth"]["clientId"]}}
    spec = ServerSpec.from_dict(name, raw, scope)
    blocked = config.add_block_reason(spec)
    if blocked:
        return InstallResult(False, blocked, name)

    changes = Changes()
    done = InstallResult(True, "", name)
    try:
        in_env = {v.stored or v.name: values[v.name] for v in entry.env_vars if v.target == "env" and v.name in values}
        changes.then(_export_for_check(in_env))
        changes.then((lambda: config.save_spec(ServerSpec.from_dict(name, before, scope), scope)) if before is not None
                     else (lambda: config.remove_server(name, scope)))
        done.path = config.save_spec(spec, scope)
        if scope == "project":  # you just asked for it yourself; do not leave it waiting for /mcp approve
            from axon.mcp import state as mcp_state
            choice = mcp_state.project_choice(workspace, name)
            changes.then(lambda: mcp_state.set_project_choice(workspace, name, choice))
            mcp_state.set_project_choice(workspace, name, "approved")
        if spec.oauth.get("clientId"):
            changes.then(TokenStore().undo(endpoint_key(spec)))
            drop_other_client(spec)
            if shared_sign_in.reuse(spec, workspace):
                done.shared = True
        done.message = (f"Added your OAuth client to '{name}' in {done.path}." if adding_client
                        else f"Installed '{name}' in {done.path}.")
        if check:
            _health_check(entry, spec, done, keep, timeout, health_check, workspace)
        else:
            done.message += " Health check skipped."
        if done.ok or keep:
            new = [n for v in entry.env_vars if v.name in fresh and (n := v.stored or v.name) in in_env]
            changes.then(_env_file_state(new))
            done.saved_env = save_secrets(in_env, new)
            secret = next((values[v.name] for v in client_vars if v.target == "client_secret" and v.name in values), "")
            if secret:
                changes.then(save_client_secret(spec, secret))
    except (ValueError, OSError) as e:           # a value or a settings file that cannot be written
        changes.undo()
        return InstallResult(False, f"Could not install '{name}': {e}. Nothing was changed.", name, rolled_back=True)
    except BaseException:                        # Ctrl+C as well: a secret typed for an install that did not finish is not kept
        changes.undo()
        raise
    if done.ok:
        if not check and sign_in_missing(spec):
            _needs_sign_in(done)
    elif keep:
        done.changes = changes
    else:
        changes.undo()
        done.rolled_back = True
        done.message += " The config was rolled back and nothing you entered was saved. Use --keep to keep it anyway."
    return done


def _health_check(entry: Connector, spec: ServerSpec, result: InstallResult, keep: bool, timeout: float,
                  health_check: HealthCheck, workspace: Path) -> None:
    """Connect once and write the outcome into ``result``."""
    health = health_check(spec, workspace, timeout)
    if health.status == "needs-auth" or (health.status == "connected" and sign_in_missing(spec)):
        _needs_sign_in(result)
    elif health.status == "connected":
        result.tools = health.tools
        shared = " It uses the sign-in you already have." if result.shared else ""
        result.message += f"{shared} Connected: {len(health.tools)} tool(s) discovered." + (f" But {health.error}" if health.error else "")
    else:
        result.ok = False
        result.message = friendly_error(entry, health)
        if keep:
            result.message += " The config was kept (--keep); fix the problem and run /mcp reconnect " + spec.name + "."


def _needs_sign_in(result: InstallResult) -> None:
    result.needs_login = True
    result.message += f" Sign-in needed: run {login_command(result.name)}"


def remove_connector(name: str, workspace: Path, scope: str | None = None) -> InstallResult:
    """Remove a server from the MCP config, with its stored sign-in (as ``/mcp remove`` does). Saved API keys stay
    in ~/.axon/.env."""
    config = MCPConfig(workspace)
    spec = config.get_spec(name)
    if spec is None:
        return InstallResult(False, f"'{name}' is not installed.", name)
    if not config.remove_server(name, scope):
        return InstallResult(False, f"'{name}' is not defined in your own config files "
                                    f"(it may come from a plugin or your organization).", name)
    left = config.get_spec(name)
    if spec.remote and (left is None or left.endpoint_key() != spec.endpoint_key()):
        from axon.mcp.oauth import forget
        forget(spec.resolved(workspace))
    from axon.commands.common import read_env_file
    saved = read_env_file()
    keys = [k for k in dict.fromkeys(missing_vars(json.dumps(spec.to_dict()), {})) if saved.get(k)]
    return InstallResult(True, f"Removed '{name}'." + (f" Still saved in ~/.axon/.env: {', '.join(keys)}." if keys else ""), name)


def set_connector_enabled(name: str, workspace: Path, enabled: bool) -> InstallResult:
    config = MCPConfig(workspace)
    where = config.toggle(name, disabled=not enabled)
    if where is None:
        return InstallResult(False, f"Cannot change '{name}': unknown or managed by your organization.", name)
    if enabled:
        mcp_health.clear(name)
    word = "Enabled" if enabled else "Disabled"
    return InstallResult(True, f"{word} '{name}' ({where}).", name)
