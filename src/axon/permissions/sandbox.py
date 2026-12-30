"""OS sandbox for the Bash tool.

The text-based shell guard reads the command line, so ``python3 -c "open(...)"`` slips past it. The sandbox is
enforced by the operating system instead. Policy: read anywhere except credential stores; write only inside
the workspace, the additional directories and the temp dir; no network unless ``sandbox.allowNetwork``.

macOS uses ``sandbox-exec`` with a generated profile, Linux uses ``bwrap`` (bubblewrap) when it is on PATH.
When the sandbox is on and no backend works, commands are refused rather than run unsandboxed.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from axon.errors import ToolError
from axon.permissions import netproxy

SANDBOX_TAG = "[sandbox]"
_DENIED_OUTPUT = re.compile(r"Operation not permitted|Permission denied|Read-only file system|"
                            r"Network is unreachable|PermissionError|nodename nor servname", re.IGNORECASE)


@dataclass(frozen=True)
class Policy:
    workspace: Path
    extra_dirs: tuple[Path, ...] = ()
    allow_network: bool = False
    home: Path | None = None
    axon_home: Path | None = None
    tmp: tuple[Path, ...] = field(default_factory=tuple)
    hosts: tuple[str, ...] | None = None      # sandbox.allowedHosts; None: network is all or nothing
    proxy_port: int = 0


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "sandbox_enabled", False))


_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_BWRAP_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/run/current-system/sw/bin", "/run/wrappers/bin")


def _bwrap() -> str:
    """bubblewrap from a system folder. Never through PATH: a project could put its own program there."""
    return shutil.which("bwrap", path=os.pathsep.join(_BWRAP_DIRS)) or ""


def backend() -> tuple[str | None, str]:
    """(backend name, "") when this machine can sandbox, else (None, the reason)."""
    if sys.platform == "darwin":
        if os.access(_SANDBOX_EXEC, os.X_OK):
            return "sandbox-exec", ""
        return None, f"{_SANDBOX_EXEC} was not found"
    if sys.platform.startswith("linux"):
        if _bwrap():
            return "bwrap", ""
        return None, "bwrap (bubblewrap) is not installed in a system folder; install it, for example `apt install bubblewrap`"
    return None, f"no sandbox backend exists for {sys.platform}"


def _real(p: Path | str) -> Path:
    try:
        return Path(os.path.realpath(os.path.expanduser(str(p))))
    except OSError:
        return Path(p)


def policy_for(settings: Any) -> Policy:
    from axon.storage import axon_home
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    tmp = {_real(tempfile.gettempdir())}
    if sys.platform == "darwin":
        tmp.add(_real("/tmp"))
    else:
        tmp.add(Path("/tmp"))
    hosts = netproxy.configured_hosts()
    return Policy(
        workspace=_real(getattr(settings, "workspace", Path.cwd())),
        extra_dirs=tuple(_real(d) for d in (getattr(settings, "additional_dirs", None) or [])),
        # a list of hosts is narrower than "all"; where Axon cannot enforce the list, there is no network
        allow_network=bool(getattr(settings, "sandbox_allow_network", False)) and hosts is None,
        hosts=None if hosts is None else tuple(hosts),
        home=home, axon_home=axon_home(), tmp=tuple(sorted(tmp)))


def write_roots(policy: Policy) -> list[Path]:
    return [policy.workspace, *policy.extra_dirs, *policy.tmp]


def _axon_homes(policy: Policy) -> list[Path]:
    """The Axon home in use and the default one, each as written and resolved."""
    homes = [policy.axon_home, policy.home / ".axon" if policy.home is not None else None]
    return list(dict.fromkeys(q for h in homes if h is not None for q in (h, _real(h))))


def credential_paths(policy: Policy) -> list[Path]:
    """Credential stores to hide, whether or not they exist yet."""
    from axon import storage
    from axon.permissions import paths
    out: list[Path] = []
    if policy.home is not None:
        out += [policy.home / n for n in sorted(paths._CREDENTIAL_PARTS) if n.startswith(".")]
        out += [policy.home / a / b for a, b in sorted(paths._CREDENTIAL_PAIRS)]
    for home in _axon_homes(policy):
        out += [home / n for n in (*storage.SECRET_HOME_FILES, *storage.SECRET_HOME_DIRS)]
        out += paths.axon_secret_files(home)
    out += paths.credential_stores()
    return list(dict.fromkeys(q for p in out for q in (p, _real(p))))


def _q(p: Path) -> str:
    return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sbpl_regex(text: str) -> str:
    """*text* as a literal inside a profile's ``#"..."`` regular expression, which cannot hold a double quote."""
    return re.escape(text).replace("\\ ", " ").replace('"', ".")


def build_profile(policy: Policy) -> str:
    """The sandbox-exec profile. Later rules win, so the denials come after the allowances."""
    from axon import storage
    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    lines.append('(allow file-write* (regex #"^/dev/(null|zero|tty|dtracehelper|fd/[0-9]+|stdout|stderr)$"))')
    for root in write_roots(policy):
        lines.append(f"(allow file-write* (subpath {_q(root)}))")
    hidden = credential_paths(policy)
    for p in hidden:
        lines.append(f"(deny file-read* file-write* (subpath {_q(p)}))")
    for home in _axon_homes(policy):        # copies a program makes while the command runs, such as .env.x1y2
        for rx in storage.secret_home_regexes():
            lines.append(f'(deny file-read* file-write* (regex #"^{_sbpl_regex(str(home))}/{rx}$"))')
    # Renaming a folder that holds a store would give the store a path no rule names.
    roots = write_roots(policy)
    above = {a for p in hidden for a in p.parents if any(a == r or r in a.parents for r in roots)}
    for a in sorted(above):
        lines.append(f"(deny file-write-unlink (literal {_q(a)}))")
    if not policy.allow_network:
        lines.append("(deny network*)")
    if policy.proxy_port:
        lines.append(f'(allow network-outbound (remote ip "localhost:{policy.proxy_port}"))')
    if policy.hosts is not None:            # the list of hosts is the person's to change, not a command's
        for home in _axon_homes(policy):
            lines.append(f"(deny file-write* (literal {_q(home / 'settings.json')}))")
    return "\n".join(lines) + "\n"


def _bwrap_argv(argv: list[str], policy: Policy) -> list[str]:
    # A session of its own, so the command cannot type into this terminal, and no view of other processes.
    out = [_bwrap() or "/usr/bin/bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for root in write_roots(policy):
        if root.exists():
            out += ["--bind", str(root), str(root)]
    for p in credential_paths(policy):
        if p.is_dir():
            out += ["--tmpfs", str(p)]
        elif p.exists():
            out += ["--ro-bind", "/dev/null", str(p)]
    if not policy.allow_network:
        out.append("--unshare-net")
    return out + ["--"] + argv


def wrap_argv(argv: list[str], settings: Any, writable: tuple[Path, ...] = ()) -> list[str]:
    """*argv* wrapped to run sandboxed. Raises ToolError when the sandbox is on but cannot be used."""
    if not enabled(settings):
        return argv
    name, why = backend()
    if name is None:
        raise ToolError(f"{SANDBOX_TAG} the Bash sandbox is on but unavailable: {why}. Refusing to run the command "
                        f"unsandboxed. Install the missing tool, or turn the sandbox off with /sandbox off.")
    policy = policy_for(settings)
    if writable:
        policy = replace(policy, extra_dirs=(*policy.extra_dirs, *(_real(p) for p in writable)))
    if name == "sandbox-exec":
        if policy.hosts is not None:
            try:
                proxy = netproxy.proxy()
            except OSError as e:
                raise ToolError(f"{SANDBOX_TAG} the network proxy could not start ({e}), so the command did not run.") from e
            proxy.allowed = list(policy.hosts)
            policy = replace(policy, proxy_port=proxy.port)
            argv = ["/usr/bin/env", *netproxy.environment(proxy.port), *argv]
        return [_SANDBOX_EXEC, "-p", build_profile(policy)] + argv
    return _bwrap_argv(argv, policy)


def start_failure(output: str, code: int | None) -> str | None:
    """The sandbox tool's own error when it could not start (as opposed to the command failing)."""
    if code in (None, 0):
        return None
    head = output.strip().splitlines()[0] if output.strip() else ""
    if head.startswith(("sandbox-exec:", "bwrap:")):
        return head
    return None


def denial_note(output: str, code: int | None) -> str:
    """A note for a failed command whose output looks like an OS denial, so it is not mistaken for a plain failure."""
    if code in (None, 0) or not _DENIED_OUTPUT.search(output or ""):
        return ""
    return (f"{SANDBOX_TAG} this failure may come from the sandbox, not the command: writes outside the workspace, "
            f"additional directories and temp dir, reads of credential stores, and network access are blocked. "
            f"/sandbox status shows the policy; /sandbox off turns it off.")


def status_text(settings: Any) -> str:
    name, why = backend()
    on = enabled(settings)
    p = policy_for(settings)
    net = "allowed (sandbox.allowNetwork)" if p.allow_network else "blocked"
    if p.hosts is not None:
        net = (f"through Axon's proxy, to: {', '.join(p.hosts) or 'no listed host'} (sandbox.allowedHosts); others ask once; "
               "private and local addresses are refused; only HTTP and HTTPS"
               if name == "sandbox-exec" else "blocked (sandbox.allowedHosts is enforced on macOS only)")
    lines = [f"Bash sandbox: {'on' if on else 'off'}"]
    lines.append(f"Backend: {name}" if name else f"Backend: unavailable ({why})")
    if on and not name:
        lines.append("Bash commands are refused while the sandbox is on and unavailable.")
    lines += [
        "Enforced by the OS, for every Bash command and the processes it starts:",
        "  Read: anywhere, except credential stores (~/.ssh, ~/.aws, ~/.gnupg, ~/.netrc, ~/.kube, ~/.azure, "
        "~/.git-credentials, ~/.pgpass, ~/.vault, and the files in ~/.axon that hold keys, tokens or sign-ins)",
        "  Write: only inside the workspace, additional directories and the temp dir:",
        *[f"    {r}" for r in write_roots(p)],
        f"  Network: {net}",
        "Not enforced:",
        "  The Read, Write and Edit tools and MCP servers run in Axon itself, outside the sandbox (the "
        "permission rules and protected-path checks cover them).",
        "  Hooks and web tools are not sandboxed. Reads of files outside the credential list are not restricted.",
    ]
    if name == "sandbox-exec":
        lines.append("  macOS sandbox-exec is deprecated by Apple but still enforced by the kernel.")
    return "\n".join(lines)
