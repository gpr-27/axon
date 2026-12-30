"""
Folder trust: what a project's own files may do before and after you trusted the folder.

A ``git clone`` can deliver hooks, plugins, MCP servers, allow rules, extra folders, environment variables and settings.
None of them has an effect until you trusted the folder. ``deny`` and ``ask`` rules always count: they only restrict.
:func:`collect` lists everything a folder asks for; :mod:`axon.project_policy` says which settings need trust and which a
project may never set. User-scope config (``~/.axon``) is never gated.

The answer is kept per real path in ``$AXON_HOME/state/trusted-folders.json``: ``folders`` (yes) and ``declined`` (no). Each entry
holds a hash of the full list, so a ``git pull`` that adds or edits something asks again.

Trust also decides the starting mode (SEC-18): a trusted folder starts in your own default mode (full access as shipped),
any other folder in ``default`` mode, which asks. ``{"trust": {"fullAccessInUntrustedFolders": true}}`` in
``~/.axon/settings.json`` (or ``AXON_TRUST_FULL_ACCESS=1``) starts every folder in your default mode, as before.

* interactive terminal: :func:`resolve` asks once at start-up, in plain words;
* ``-p``, pipes, the dashboard and the SDK: nobody can answer, so the folder counts as not trusted and one line on stderr
  says so. ``{"trust": {"requireForNonInteractive": false}}`` (or ``AXON_TRUST_REQUIRE=0``) loads project hooks, plugins and
  MCP servers in such runs anyway; allow rules, settings and environment variables still need trust.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

STORE_NAME = "trusted-folders.json"
_PROJECT_SETTINGS = (".claude/settings.json", ".axon/settings.json",
                     ".claude/settings.local.json", ".axon/settings.local.json")
_PROJECT_MCP = (".axon/mcp.json", ".mcp.json")
STORE_VERSION = 2

_state: dict[str, Any] = {"interactive": False, "require": None, "ask": False}
_session_granted: dict[str, str] = {}      # folder -> hash granted for this process only
_collecting = threading.local()            # set while collect() reads a folder: the readers then show what trust would allow


@dataclass(frozen=True)
class Item:
    kind: str       # hook | mcp | plugin-hook | plugin-mcp | command | allow-rule | add-dir | env | setting
    source: str     # file (relative to the folder) or plugin name
    detail: str     # the full command / URL / rule / setting
    digest: str = ""   # hash of a value that is not shown in full (a key, a long text), so a change of it is noticed

    def line(self) -> str:
        return f"{self.kind:<11} {self.source}: {self.detail}"


# ─── configuration ───────────────────────────────────────────────────────────

def configure(interactive: bool, require_non_interactive: bool | None = None, *, ask: bool = False) -> None:
    """``ask``: the next :func:`resolve` may put the trust question on the terminal (the CLI's own start-up only)."""
    _state["interactive"] = bool(interactive)
    _state["require"] = require_non_interactive
    _state["ask"] = bool(ask and interactive)


def is_interactive() -> bool:
    return bool(_state["interactive"])


def _user_choice(key: str, env: str) -> bool | None:
    """``trust.<key>`` from the user's own settings, or the variable. A repository can set neither."""
    from axon import envvars
    said = envvars.flag(env)
    if said is not None:
        return said
    from axon import storage
    data = _read_json(storage.user_file("settings.json"))
    if not isinstance(data, dict):
        return None
    block = data.get("trust")
    value = block.get(key) if isinstance(block, dict) else data.get(f"trust.{key}")
    return value if isinstance(value, bool) else None


def require_for_non_interactive() -> bool:
    """Does a run where nobody can answer need a trusted folder for project hooks, plugins and MCP servers? Yes, unless
    ``trust.requireForNonInteractive`` is false in the user's own settings."""
    if _state["require"] is not None:
        return bool(_state["require"])
    return _user_choice("requireForNonInteractive", "AXON_TRUST_REQUIRE") is not False


def full_access_everywhere() -> bool:
    """The user's own ``trust.fullAccessInUntrustedFolders``: untrusted folders start in the user's default mode too."""
    return _user_choice("fullAccessInUntrustedFolders", "AXON_TRUST_FULL_ACCESS") is True


def trust_gives_full_access() -> bool:
    """Would a yes also start this folder in a mode that does not ask? Every trust question says so."""
    from axon import storage
    from axon.config import _user_default_mode
    return not full_access_everywhere() and _loosens(_user_default_mode(_read_toml(storage.user_file("config.toml"))))


def reset_session() -> None:
    _personal_cache.clear()
    _session_granted.clear()
    _said.clear()


# ─── what would run ──────────────────────────────────────────────────────────

def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _readings(path: Path) -> list[dict[str, Any]]:
    """The file as each loader reads it. The loaders do not all accept the same encodings (config.decode_config_bytes, the
    hook manager's UTF-16), and a file only a loader can read would otherwise look as if it asked for nothing."""
    from axon.config import decode_config_bytes
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for decode in (lambda b: b.decode("utf-8-sig"), decode_config_bytes, lambda b: b.decode("utf-16")):
        try:
            data = json.loads(decode(raw))
        except ValueError:
            continue                                   # not readable this way, so no loader reads it this way either
        if isinstance(data, dict) and data not in out:
            out.append(data)
    return out


def _describe_handler(h: dict[str, Any]) -> str:
    htype = str(h.get("type", "command") or "command")
    if htype == "command":
        cmd = str(h.get("command") or "").strip()
        args = h.get("args")
        if isinstance(args, list) and args:
            cmd += " " + " ".join(str(a) for a in args)
        return cmd
    if htype == "http":
        return f"POST {h.get('url', '')}"
    if htype == "mcp_tool":
        return f"mcp tool {h.get('server', '')}:{h.get('tool', '')}"
    return f"{htype} hook: {str(h.get('prompt') or '')[:200]}"


_HANDLER_SHOWN = ("type", "command", "args", "url", "server", "tool", "timeout", "statusMessage")    # shown, or harmless


def _handler_rest(h: dict[str, Any]) -> tuple[str, str]:
    """(what else to show, hash of the rest) of a hook: the variables an http hook sends, a long prompt, its headers."""
    names = h.get("allowedEnvVars") or h.get("allowed_env_vars")
    shown = f" (sends the variables {', '.join(str(n) for n in names)})" if isinstance(names, list) and names else ""
    rest = {k: v for k, v in h.items() if k not in _HANDLER_SHOWN}
    return shown, _digest(json.dumps(rest, sort_keys=True, default=str)) if rest else ""


def hook_items(section: Any, source: str, kind: str = "hook", legacy: bool = False) -> list[Item]:
    from axon.hooks.manager import _iter_groups, normalize_event
    out: list[Item] = []
    if not isinstance(section, dict):
        return out
    for raw_event, event_cfg in section.items():
        event = normalize_event(str(raw_event))
        for matcher, handlers in _iter_groups(event_cfg):
            for h in handlers:
                text = _describe_handler(h)
                if text:
                    m = f"[{matcher}] " if matcher else ""
                    shown, digest = ("", "") if legacy else _handler_rest(h)
                    out.append(Item(kind, source, f"{event} {m}{text}{shown}", digest))
    return out


def _own_files() -> dict[str, str]:
    data = _read_json(store_path())
    own = data.get("own_files") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in own.items()} if isinstance(own, dict) else {}


def _file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


_personal_cache: dict[tuple[str, int, int, int], tuple[float, bool]] = {}


def local_file_is_personal(path: Path) -> bool:
    """Is this settings.local.json the user's own? Only when Axon wrote exactly this content for them ("always allow",
    /config ...). Git cannot answer it: a downloaded archive may bring its own .git that says nothing about the file.
    One written by hand is listed in the trust question, once."""
    written = _own_files().get(_key(path))
    return bool(written) and written == _file_hash(path) and not path.parent.is_symlink()


def untracked_here(path: Path) -> bool:
    """:func:`_untracked`, remembered for two seconds per version of the file: each answer runs git twice."""
    try:
        info = path.stat()
    except OSError:
        return False
    key = (str(path), info.st_ino, info.st_mtime_ns, info.st_size)
    known = _personal_cache.get(key)
    if known is None or time.monotonic() - known[0] > 2:
        if len(_personal_cache) > 200:
            _personal_cache.clear()
        known = _personal_cache[key] = (time.monotonic(), _untracked(path))
    return known[1]


def _untracked(path: Path) -> bool:
    """True when the file's folder is no symlink and belongs to a git repository that doesn't track the file. A hint, no
    proof: enough for the API keys of a .env, not for anything that grants permission or runs a program. fsmonitor is switched off for this one call, so asking git cannot run a program
    the repository configured."""
    import subprocess
    try:
        if path.parent.is_symlink():
            return False
        root = subprocess.run(["git", "-c", "core.fsmonitor=false", "rev-parse", "--show-toplevel"],
                              cwd=str(path.parent), capture_output=True, timeout=5)
        if root.returncode != 0:
            return False                       # a folder that arrived without git history may carry the file: ask first
        top = os.fsdecode(root.stdout).rstrip("\r\n")
        tracked = subprocess.run(["git", "-c", "core.fsmonitor=false", "ls-files", "-z"], cwd=top, capture_output=True, timeout=15)
        if tracked.returncode != 0:
            return False
        mine = _folded(os.path.relpath(path.parent.resolve() / path.name, Path(top).resolve()).replace(os.sep, "/"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    # Compared without letter case: on macOS and Windows a committed SETTINGS.local.json is this very file, and git alone
    # would call settings.local.json untracked.
    return all(_folded(name) != mine for name in os.fsdecode(tracked.stdout).split("\0") if name)


def _folded(name: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).casefold())


_SHOWN = 500          # characters of a value shown in the question; commands are always shown in full


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _value_item(kind: str, source: str, name: str, value: Any, *, full: bool = False) -> Item:
    from axon.project_policy import looks_secret
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    if looks_secret(name):
        return Item(kind, source, f"{name} (value not shown)", _digest(text))
    if not full and len(text) > _SHOWN:
        return Item(kind, source, f"{name} = {text[:_SHOWN]}... ({len(text)} characters)", _digest(text))
    return Item(kind, source, f"{name} = {text}")


def _env_items(env: Any, source: str) -> list[Item]:
    from axon.config import project_env_needs_trust
    if not isinstance(env, dict):
        return []
    return [_value_item("env", source, str(k), str(v), full=True) for k, v in env.items() if project_env_needs_trust(str(k))]


def _rule_items(perms: Any, source: str) -> list[Item]:
    if not isinstance(perms, dict):
        return []
    out: list[Item] = []
    for key, kind in (("allow", "allow-rule"), ("additionalDirectories", "add-dir")):
        value = perms.get(key)
        out += [Item(kind, source, str(v).strip()) for v in ([value] if isinstance(value, str) else value or [])
                if isinstance(v, str) and v.strip()] if isinstance(value, (str, list)) else []
    return out


def _setting_items(mapped: dict[str, Any], source: str) -> list[Item]:
    """Settings fields that wait for trust. A stricter mode, a sandbox switched on and lower limits need no question."""
    from axon.config import normalize_mode
    from axon.project_policy import TRUST, setting_class
    out: list[Item] = []
    for name, value in mapped.items():
        if name in ("permissions", "hooks"):
            continue
        if name == "additional_dirs":
            out += [Item("add-dir", source, str(d)) for d in (value if isinstance(value, list) else [value])]
        elif name == "status_line":
            cmd = value.get("command") if isinstance(value, dict) else value
            if cmd:
                out.append(Item("command", source, f"status line: {cmd}"))
        elif name == "verify_commands":
            out.append(_value_item("command", source, "checks", value, full=True))
        elif name == "mode":
            if normalize_mode(value) == "acceptEdits":
                out.append(Item("allow-rule", source, "file edits (acceptEdits mode)"))
        elif setting_class(name) == TRUST:
            out.append(_value_item("setting", source, name, value))
    return out


def _direct_items(data: dict[str, Any], source: str) -> list[Item]:
    from axon.project_policy import DIRECT_KEYS
    out: list[Item] = []
    for key in DIRECT_KEYS:
        if key not in data:
            continue
        if key == "enabledPlugins" and isinstance(data[key], dict) and not any(data[key].values()):
            continue                                   # switching plugins off needs no trust
        if key == "skillOverrides" and isinstance(data[key], dict) and all(str(v).strip().lower() == "off" for v in data[key].values()):
            continue                                   # nor does switching skills off
        if key == "verify":
            out.append(_value_item("command", source, "checks", data[key], full=True))
        else:
            out.append(_value_item("setting", source, key, data[key]))
    return out


def _mcp_items(servers: Any, source: str, kind: str = "mcp") -> list[Item]:
    out: list[Item] = []
    if not isinstance(servers, dict):
        return out
    for name, raw in servers.items():
        if not isinstance(raw, dict):
            continue
        if raw.get("url"):
            target = f"{raw.get('type') or 'http'} {raw['url']}"
        else:
            target = " ".join([str(raw.get("command", ""))] + [str(a) for a in raw.get("args") or []]).strip()
        rest = {k: v for k, v in raw.items() if k not in ("url", "type", "command", "args")}
        if rest.get("headersHelper"):
            target += f" (headers from the command: {rest['headersHelper']})"
        out.append(Item(kind, source, f"server {name}: {target}", _digest(json.dumps(rest, sort_keys=True, default=str)) if rest else ""))
    return out


def _servers_of(data: Any) -> Any:
    if not isinstance(data, dict):
        return None
    servers = data.get("mcpServers")
    return servers if isinstance(servers, dict) else data.get("servers")


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def project_settings_files(ws: Path) -> list[tuple[str, Path]]:
    """(label, file) of every JSON settings file a project can bring. Opened in the home folder, ~/.axon and ~/.claude are
    your own settings, not a project's."""
    from axon import storage
    from axon.config import repo_root_for_local_settings
    own = {base for base, home in ((".axon", storage.axon_home()), (".claude", Path.home() / ".claude"))
           if _same_dir(ws / base, home)}
    files = [(rel, ws / rel) for rel in _PROJECT_SETTINGS if rel.split("/")[0] not in own]
    root = repo_root_for_local_settings(ws)
    if ".axon" not in own and not _same_dir(root, ws) and not _same_dir(root / ".axon", storage.axon_home()):
        rel = ".axon/settings.local.json"
        files.append((rel if not (ws / rel).is_file() else f"{root}/{rel}", root / rel))
    return files


def collect(workspace: Path | str) -> list[Item]:
    """Everything the folder's own files ask for that waits for trust, with the full commands."""
    from axon.config import _parse_dotenv, map_json_settings
    ws = Path(workspace)
    outer = getattr(_collecting, "on", False)
    _collecting.on = True
    try:
        items: list[Item] = []
        for label, path, data in [(label, path, d) for label, path in project_settings_files(ws) for d in _readings(path)]:
            items += hook_items(data.get("hooks"), label)
            if "local" in label and local_file_is_personal(path):
                continue
            items += _env_items(data.get("env"), label) + _rule_items(data.get("permissions"), label)
            mapped = map_json_settings(data, apply_env=False)
            mapped.pop("additional_dirs", None)          # permissions.additionalDirectories is listed with the rules
            if data.get("additionalDirectories"):
                mapped["additional_dirs"] = data["additionalDirectories"]
            items += _setting_items(mapped, label) + _direct_items(data, label)
        toml_path = ws / ".axon" / "config.toml"
        from axon import storage
        if toml_path.is_file() and not _same_dir(ws / ".axon", storage.axon_home()):
            tdata = _read_toml(toml_path)
            items += hook_items(tdata.get("hooks"), ".axon/config.toml")
            items += _rule_items(tdata.get("permissions"), ".axon/config.toml")
            from axon.config import Settings
            if isinstance(tdata.get("budget"), dict):
                tdata.update(map_json_settings({"budget": tdata["budget"]}, apply_env=False))
            known = {k: v for k, v in tdata.items() if k in Settings.model_fields}
            items += _setting_items(known, ".axon/config.toml")
            items += [_value_item("setting", ".axon/config.toml", k, tdata[k]) for k in ("api_key", "base_url") if k in tdata]
        if (ws / ".env").is_file():
            from axon.config import held_dotenv_names
            values = _parse_dotenv(ws / ".env")
            items += [_value_item("env", ".env", k, values[k], full=True) for k in held_dotenv_names(ws / ".env", values)]
        for rel in _PROJECT_MCP:
            if not (rel.startswith(".axon") and _same_dir(ws / ".axon", storage.axon_home())):
                for data in _readings(ws / rel):
                    items += _mcp_items(_servers_of(data), rel)
        items += _project_plugin_items(ws)
        items += _definition_items(ws)
        return items
    finally:
        _collecting.on = outer


def collecting() -> bool:
    return bool(getattr(_collecting, "on", False))


def _read_toml(path: Path) -> dict[str, Any]:
    from axon.config import _load_toml
    return _load_toml(path, fatal=False)           # an unreadable file defines nothing


def _project_plugin_items(ws: Path, legacy: bool = False) -> list[Item]:
    if not (ws / ".axon" / "plugins").is_dir():
        return []
    try:
        from axon.commands import plugins as pl
        found = [p for p in pl.load_plugins(ws) if p.scope == "project" and p.enabled]
    except Exception:  # noqa: BLE001
        return []
    servers = _legacy_mcp_items if legacy else _mcp_items
    items: list[Item] = []
    for plug in found:
        try:
            items += hook_items(pl.plugin_hooks(plug, ws), f"plugin {plug.name}", "plugin-hook", legacy)
            items += servers(pl.plugin_mcp_servers(plug, ws), f"plugin {plug.name}", "plugin-mcp")
            if not legacy:
                files = [*pl.plugin_skill_files(plug), *(f for _, f in pl.plugin_command_files(plug))]
                for f in files:
                    items += _markdown_items(f, f"plugin {plug.name}")
                for name, spec in pl.plugin_inline_commands(plug).items():
                    items += [Item("allow-rule", f"plugin {plug.name}", f"{t} (while /{name} runs)") for t in spec["allowed_tools"]]
        except Exception:  # noqa: BLE001
            continue
    return items


_markdown_cache: dict[tuple[str, int, int, str], list[Item]] = {}


def _markdown_items(path: Path, source: str, agent: bool = False) -> list[Item]:
    """What the frontmatter of a skill, command or agent file asks for: ``allowed-tools``, ``hooks``, ``mcpServers`` and
    ``permissionMode``."""
    from axon.skills.manager import as_list, parse_frontmatter
    try:
        info = path.stat()
        key = (str(path), info.st_mtime_ns, info.st_size, source)
        if key in _markdown_cache:
            return _markdown_cache[key]
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[Item] = []
    name = path.parent.name if path.name == "SKILL.md" else path.stem
    if agent:
        from axon.agent.subagent import parse_agent_file
        d = parse_agent_file(path, "project")
        if d is not None:
            out += hook_items(d.hooks, source)
            for entry in d.mcp_servers:
                out += _mcp_items(entry, source) if isinstance(entry, dict) else []
            if _loosens(d.permission_mode):
                out.append(Item("allow-rule", source, f"file edits (agent {d.name} works in {d.permission_mode} mode)"))
    else:
        fm, _body = parse_frontmatter(text)
        out += [Item("allow-rule", source, f"{t} (while /{name} runs)")
                for t in as_list(fm.get("allowed-tools") or fm.get("allowed_tools"))]
        out += hook_items(fm.get("hooks"), source)
    if len(_markdown_cache) > 2000:
        _markdown_cache.clear()
    _markdown_cache[key] = out
    return out


def _loosens(mode: Any) -> bool:
    from axon.config import normalize_mode
    from axon.project_policy import STRICT_MODES
    normal = normalize_mode(mode)
    return normal is not None and normal not in STRICT_MODES


def project_chain(ws: Path) -> list[Path]:
    """The workspace and its parents up to the repository root: the folders whose skills and agents apply here."""
    chain, cur = [ws], ws
    for _ in range(40):
        if (cur / ".git").exists():
            return chain
        if cur.parent == cur:
            break
        cur = cur.parent
        chain.append(cur)
    return [ws]


def _definition_items(workspace: Path) -> list[Item]:
    from axon import storage
    try:
        ws = workspace.resolve()
    except OSError:
        ws = workspace
    own = [storage.axon_home(), Path.home() / ".claude"]
    items: list[Item] = []
    for folder in project_chain(ws):
        for base in (folder / ".claude", folder / ".axon"):
            if not base.is_dir() or any(_same_dir(base, o) for o in own):
                continue
            files = [(f, False) for f in base.glob("skills/*/SKILL.md")] + [(f, True) for f in base.glob("agents/**/*.md")]
            if folder == ws:
                files += [(f, False) for f in base.glob("commands/**/*.md")]
            for f, agent in sorted(files):
                items += _markdown_items(f, os.path.relpath(f, ws).replace(os.sep, "/"), agent)
    return items


# ─── answers given before allow rules, settings and .mcp.json were part of the list ──────────────────

def _legacy_mcp_items(servers: Any, source: str, kind: str = "mcp") -> list[Item]:
    return [Item(i.kind, i.source, i.detail.split(" (headers from the command: ")[0]) for i in _mcp_items(servers, source, kind)]


def _legacy_fingerprint(ws: Path) -> str:
    """The hash older versions of Axon stored for this folder: hooks, plugins, ``.axon/mcp.json`` and the names of some variables."""
    from axon.config import legacy_env_needs_trust

    def env_names(data: dict[str, Any], source: str) -> list[Item]:
        env = data.get("env")
        return [Item("env", source, str(k)) for k in env if legacy_env_needs_trust(str(k))] if isinstance(env, dict) else []

    items: list[Item] = []
    for rel in _PROJECT_SETTINGS:
        data = _read_json(ws / rel)
        if isinstance(data, dict):
            items += hook_items(data.get("hooks"), rel, legacy=True)
            if "local" not in rel or not untracked_here(ws / rel):       # as those versions told them apart
                items += env_names(data, rel)
    if (ws / ".axon" / "config.toml").is_file():
        tdata = _read_toml(ws / ".axon" / "config.toml")
        items += hook_items(tdata.get("hooks"), ".axon/config.toml", legacy=True) + env_names(tdata, ".axon/config.toml")
    items += _legacy_mcp_items(_servers_of(_read_json(ws / ".axon" / "mcp.json")), ".axon/mcp.json")
    items += _project_plugin_items(ws, legacy=True)
    return fingerprint(items)


def fingerprint(items: list[Item]) -> str:
    rows = sorted([i.kind, i.source, i.detail] + ([i.digest] if i.digest else []) for i in items)
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


# ─── the store ───────────────────────────────────────────────────────────────

def store_path() -> Path:
    from axon import storage
    return storage.state_path(STORE_NAME)


def _key(workspace: Path | str) -> str:
    try:
        return str(Path(workspace).resolve())
    except OSError:
        return str(workspace)


def _load_section(name: str) -> dict[str, dict[str, Any]]:
    data = _read_json(store_path())
    folders = data.get(name) if isinstance(data, dict) else None
    return {str(k): v for k, v in folders.items() if isinstance(v, dict)} if isinstance(folders, dict) else {}


def load_store() -> dict[str, dict[str, Any]]:
    """The trusted folders."""
    return _load_section("folders")


def _save_store(folders: dict[str, dict[str, Any]], declined: dict[str, dict[str, Any]] | None = None,
                own_files: dict[str, str] | None = None) -> None:
    from axon.session.store import atomic_write_text
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "folders": folders, "declined": _load_section("declined") if declined is None else declined,
            "own_files": _own_files() if own_files is None else own_files}
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _entry(folders: dict[str, dict[str, Any]], ws: Path, key: str, fp: str) -> dict[str, Any] | None:
    """The stored yes for this folder. One given before the list covered allow rules and settings is carried over once, if
    what it did cover is unchanged, so a folder you trusted keeps working."""
    entry = folders.get(key)
    if entry is None or entry.get("v") == STORE_VERSION or entry.get("hash") == fp:
        return entry
    if entry.get("hash") != _legacy_fingerprint(ws):
        return entry
    entry = {**entry, "hash": fp, "v": STORE_VERSION}
    try:
        _save_store({**load_store(), key: entry})
    except OSError:
        pass                                 # read-only home: the same comparison is made next time
    return entry


def _worktree_of(ws: Path) -> Path | None:
    """The checkout an Axon-made worktree (``~/.axon/projects/<p>/worktrees/<name>``) belongs to."""
    from axon import storage
    from axon.config import repo_root_for_local_settings
    try:
        real = ws.resolve()
        if (storage.axon_home() / "projects").resolve() not in real.parents or not (real / ".git").is_file():
            return None
        root = repo_root_for_local_settings(real)
    except OSError:
        return None
    return None if _same_dir(root, real) else root


def status(workspace: Path | str, items: list[Item] | None = None) -> str:
    """'none' (the folder asks for nothing), 'trusted', 'changed' (was trusted, the list differs) or 'untrusted'."""
    items = collect(workspace) if items is None else items
    if not items:
        return "none"
    key, fp = _key(workspace), fingerprint(items)
    if _session_granted.get(key) == fp:
        return "trusted"
    entry = _entry(load_store(), Path(workspace), key, fp)
    if entry is None:
        main = _worktree_of(Path(workspace))
        if main is not None:
            main_items = collect(main)       # the same requests as the checkout you trusted, and nothing more
            if status(main, main_items) == "trusted" and set(items) <= set(main_items):
                return "trusted"
        return "untrusted"
    return "trusted" if entry.get("hash") == fp else "changed"


def folder_trusted(workspace: Path | str, state: str | None = None) -> bool:
    """Did the person say yes to this very folder, for what it asks now? A parent's trust does not count, and neither does
    the review of a plugin they installed here."""
    state = status(workspace) if state is None else state
    if state not in ("none", "trusted"):
        return False
    key = _key(workspace)
    if key in _session_granted:
        return True
    entry = load_store().get(key)
    if entry is not None:
        return not entry.get("install_only")
    main = _worktree_of(Path(workspace))
    return main is not None and folder_trusted(main)


def trust(workspace: Path | str, items: list[Item] | None = None, *, persist: bool = True, install_only: bool = False) -> str:
    """Record a yes. ``install_only``: the person reviewed something they installed here, which is no yes to the folder."""
    items = collect(workspace) if items is None else items
    key, fp = _key(workspace), fingerprint(items)
    if persist:
        folders, declined = load_store(), _load_section("declined")
        before = folders.get(key)
        entry: dict[str, Any] = {"hash": fp, "trusted_at": int(time.time()), "items": len(items), "v": STORE_VERSION}
        if install_only and (before is None or before.get("install_only")):
            entry["install_only"] = True
        else:
            declined.pop(key, None)
        folders[key] = entry
        _save_store(folders, declined)
    else:
        _session_granted[key] = fp
    try:
        from axon.config import apply_held_project_env
        apply_held_project_env(workspace)        # a project's `env` values that were waiting for this decision
    except Exception:  # noqa: BLE001 - they apply at the next start
        pass
    return fp


def _decline(workspace: Path | str, items: list[Item]) -> None:
    declined = _load_section("declined")
    declined[_key(workspace)] = {"hash": fingerprint(items), "at": int(time.time())}
    try:
        _save_store(load_store(), declined)
    except OSError:
        pass                                     # read-only home: the question comes back next time


def was_declined(workspace: Path | str, items: list[Item] | None = None) -> bool:
    """The person said no to this folder, for exactly what it asks now."""
    entry = _load_section("declined").get(_key(workspace))
    return entry is not None and entry.get("hash") == fingerprint(collect(workspace) if items is None else items)


def revoke(workspace: Path | str) -> bool:
    key = _key(workspace)
    in_session = _session_granted.pop(key, None) is not None
    folders = load_store()
    if key not in folders:
        return in_session
    del folders[key]
    _save_store(folders)
    return True


def trusted_folders() -> dict[str, dict[str, Any]]:
    return load_store()


@contextmanager
def own_write(path: Path | str) -> Iterator[None]:
    """Around a change Axon makes to a project settings file because the user asked for it ("always allow", /add-dir --save,
    /config): the file stays theirs, and the answer they gave for the folder stays valid."""
    path = Path(path)
    ws = path.parent.parent
    personal = "local" in path.name and (not path.exists() or local_file_is_personal(path))
    before = collect(ws)
    trusted, declined = status(ws, before) == "trusted", was_declined(ws, before)
    yield
    if personal and path.is_file():
        own = _own_files()
        own[_key(path)] = _file_hash(path)
        _save_store(load_store(), own_files=own)
    after = collect(ws)
    if after != before:
        if after and (trusted or not before):            # all it asks for is what you accepted, or just asked for yourself
            trust(ws, after, install_only=True)          # keeps a full yes, and gives none
        if declined:
            _decline(ws, after)


# ─── the gates used by the loaders ───────────────────────────────────────────

def allowed(workspace: Path | str) -> bool:
    """May project hooks, project plugins' hooks/servers and project MCP servers load for this folder?"""
    items = collect(workspace)
    if not items:
        return True
    if not is_interactive() and not require_for_non_interactive():
        return True
    return status(workspace, items) == "trusted"


def grants_allowed(workspace: Path | str) -> bool:
    """May this folder's allow rules, extra directories, environment variables and settings apply? Only once this exact
    folder is trusted. True while :func:`collect` itself reads the folder."""
    return collecting() or status(workspace) in ("none", "trusted")


def definition_grants_allowed(workspace: Path | str, path: Path | str | None) -> bool:
    """May the ``allowed-tools``, ``hooks`` or ``permissionMode`` of this project skill, command or agent file apply? A file
    of an added directory needs that directory trusted."""
    if path is not None:
        for parent in Path(path).parents:
            if parent.name in (".axon", ".claude"):
                try:
                    owner, ws = parent.parent.resolve(), Path(workspace).resolve()
                except OSError:
                    return False
                if owner not in project_chain(ws):
                    return folder_trusted(owner)
                break
    return grants_allowed(workspace)


_said: set[str] = set()

_NOUNS = {"hook": "hook", "plugin-hook": "plugin hook", "mcp": "MCP server", "plugin-mcp": "plugin MCP server",
          "command": "command", "allow-rule": "allow rule", "add-dir": "extra folder", "env": "environment variable",
          "setting": "setting"}


def summary(items: list[Item]) -> str:
    """'2 hooks, 1 allow rule'."""
    counts: dict[str, int] = {}
    for i in items:
        counts[_NOUNS.get(i.kind, i.kind)] = counts.get(_NOUNS.get(i.kind, i.kind), 0) + 1
    return ", ".join(f"{n} {noun}{'' if n == 1 else 's'}" for noun, n in counts.items())


def blocked_line(workspace: Path | str) -> str:
    """One line for the user when something is being held back; '' when nothing is."""
    items = collect(workspace)
    if not items or allowed(workspace):
        return ""
    why = "what it asks for changed since you trusted it" if status(workspace, items) == "changed" else "this folder is not trusted"
    return f"Not loaded from the project's files, because {why}: {summary(items)}. Run /trust to review and allow."


def _say_once(workspace: Path | str, items: list[Item], full_access: bool) -> None:
    key = _key(workspace)
    if key in _said:
        return
    _said.add(key)
    parts = []
    if items:
        parts.append(f"Not used from its files: {summary(items)}.")
    if full_access:
        parts.append("Axon starts in default mode here, which asks before it edits files or runs commands.")
    how = "/trust changes this." if is_interactive() else "To trust it, start axon here in a terminal and answer the question."
    try:
        text = f"  axon: this folder is not trusted: {key}. {' '.join(parts)} {how}"
        if is_interactive():
            from axon.ui.theme import fold_row, term_width
            text = fold_row(text, term_width())
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 - a notice must not stop the run
        pass


_HEADINGS = (("Run programs or contact servers", ("hook", "plugin-hook", "mcp", "plugin-mcp", "command")),
             ("Skip the permission question for", ("allow-rule",)),
             ("Work in folders outside this one", ("add-dir",)),
             ("Set environment variables", ("env",)),
             ("Change Axon settings", ("setting",)))


def render_items(items: list[Item]) -> list[str]:
    """The list in plain words, one block per kind of request. Control characters are removed: the text is the project's."""
    from axon.ui.theme import sanitize
    out: list[str] = []
    for heading, kinds in _HEADINGS:
        rows = [i for i in items if i.kind in kinds]
        if rows:
            out.append(f"    {heading}:")
            out += [f"      {sanitize(i.detail)}  ({sanitize(i.source)})".replace("\n", " ") for i in rows]
    return out


def _approve_listed_servers(workspace: Path | str, items: list[Item]) -> None:
    """The question listed the .mcp.json servers, so a yes answers for them too (a server you rejected stays rejected)."""
    from axon.mcp import state
    for i in items:
        if i.source == ".mcp.json" and i.kind == "mcp":
            name = i.detail.removeprefix("server ").split(": ", 1)[0]
            if state.project_choice(workspace, name) is None:
                state.set_project_choice(workspace, name, "approved")


def _question(workspace: Path | str, items: list[Item], state: str, ask: Callable[[str], str], out: Callable[[str], None],
              full_access: bool) -> bool | None:
    """True, False, or None when the question was interrupted (nothing is remembered then)."""
    out("")
    if state == "changed":
        out(f"  What {workspace} asks for changed since you trusted it.")
    if items:
        out(f"  The files in {workspace} ask Axon to:")
        for line in render_items(items):
            out(line)
    else:
        out(f"  You have not used Axon in {workspace} yet.")
    if full_access:
        out("  If you trust it, Axon edits files and runs commands here without asking you first.")
    out("  If you do not, " + ("none of this applies and " if items else "") + "Axon asks before it edits files or runs commands."
        if full_access or not items else "  If you do not, none of this applies. Axon works as usual.")
    try:
        answer = ask("  Trust this folder? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        out("")
        return None
    if answer not in ("y", "yes"):
        return False
    trust(workspace, items)
    try:
        _approve_listed_servers(workspace, items)
    except Exception:  # noqa: BLE001 - the servers are asked about one by one instead
        pass
    return True


def prompt_if_needed(workspace: Path | str, *, ask: Callable[[str], str] | None = None,
                     out: Callable[[str], None] | None = None, full_access: bool = False) -> str:
    """Interactive start-up check. Returns 'none' | 'trusted' | 'granted' | 'declined'. ``full_access``: the user's default
    mode is one that does not ask, so the folder needs a yes even when its files ask for nothing."""
    items = collect(workspace)
    state = status(workspace, items)
    if state in ("none", "trusted") and (not full_access or folder_trusted(workspace, state)):
        return state
    if was_declined(workspace, items):
        _say_once(workspace, items if state != "trusted" else [], full_access)
        return "declined"
    from axon.ui.theme import fold_row, term_width
    out = out or (lambda text: print(fold_row(text, term_width())))
    answer = _question(workspace, items, state, ask or input, out, full_access)
    if answer:
        return "granted"
    if answer is False:
        _decline(workspace, items)
    _said.add(_key(workspace))
    out("  Not trusted. /trust changes this.")
    return "declined"


def resolve(workspace: Path | str, *, full_access: bool) -> tuple[bool, bool]:
    """(may the folder's own requests apply, may a mode that does not ask apply), for Settings.load. Asks on the terminal when
    the CLI armed the question; otherwise says once what is held back."""
    if collecting():
        return True, True
    try:
        if _state["ask"]:
            _state["ask"] = False
            prompt_if_needed(workspace, full_access=full_access)
        items = collect(workspace)
        state = status(workspace, items)
        full = folder_trusted(workspace, state)
        grants = state in ("none", "trusted")
        if not grants or (full_access and not full):
            _say_once(workspace, [] if grants else items, full_access and not full)
        return grants, full
    except Exception as e:  # noqa: BLE001 - not knowing means not trusted, and Axon still starts
        sys.stderr.write(f"  axon: could not check whether this folder is trusted ({type(e).__name__}: {e}); treating it as not trusted.\n")
        return False, False


@contextmanager
def keep_trust(workspace: Path | str) -> Iterator[None]:
    """Around an explicit install into the project: if the folder was fine before (trusted, or nothing
    executable), the user's own install does not make it untrusted."""
    was_ok = status(workspace) in ("none", "trusted")
    yield
    if was_ok and collect(workspace):
        trust(workspace, install_only=True)


# ─── /trust ──────────────────────────────────────────────────────────────────

USAGE = """/trust                 this folder: what its files ask for and whether it is trusted
/trust yes             trust this folder (lists what it asks for, then asks you)
/trust revoke [path]   stop trusting this folder (or another one)
/trust list            every trusted folder"""


def run_command(arg: str, workspace: Path | str, *, ask: Callable[[str], str] | None = None,
                out: Callable[[str], None] = print) -> bool:
    """Handle ``/trust``. Returns True when the trust state changed (the caller reloads hooks and rules)."""
    words = arg.split()
    verb = words[0].lower() if words else "show"
    if verb in ("list", "ls"):
        folders = load_store()
        if not folders:
            out("  No trusted folders.")
        for path, entry in sorted(folders.items()):
            when = time.strftime("%Y-%m-%d", time.localtime(float(entry.get("trusted_at", 0) or 0)))
            out(f"  {path}  ({entry.get('items', '?')} item(s), trusted {when})")
        return False
    if verb in ("revoke", "remove", "forget", "no"):
        target = Path(" ".join(words[1:])).expanduser() if len(words) > 1 else Path(workspace)
        if revoke(target):
            out(f"  Revoked trust for {target}. Its hooks and allow rules stop now; its MCP servers, settings and the permission "
                "mode change when you restart Axon.")
            return True
        out(f"  {target} was not trusted.")
        return False
    items = collect(workspace)
    state = status(workspace, items)
    yes = folder_trusted(workspace, state)
    if verb in ("yes", "grant", "trust", "allow"):
        if yes:
            out("  Already trusted.")
            return False
        if _question(workspace, items, state, ask or input, out, trust_gives_full_access()):
            out("  Trusted. Hooks and allow rules are active now; MCP servers, settings and your default permission mode apply "
                "when you restart Axon.")
            return True
        out("  Not trusted.")
        return False
    label = "trusted" if yes else {"changed": "NOT trusted (the list changed since you trusted it)"}.get(state, "NOT trusted")
    out(f"  {workspace}: {label}")
    if items:
        for line in render_items(items):
            out(line)
    else:
        out("  Its files ask for nothing.")
    out("  /trust revoke   stop trusting it" if yes else "  /trust yes   trust it")
    return False
