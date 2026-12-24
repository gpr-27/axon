"""Text from outside is marked where it enters, and after it some actions ask the person (SEC-17).

Marking: the result of a web, browser, MCP, file or command tool is wrapped in ``<untrusted source="..." id="...">`` with
a random id on both ends, so nothing inside can close it.

Asking: once such text was read, :func:`guard` names the calls that send data out or change permissions, hooks, settings
or memory. The permission engine turns them into a question that no mode, hook or classifier answers. Edits and commands
in the workspace that do neither are left as they were.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_OPEN = '<untrusted source="'
_BLOCK = re.compile(r'<untrusted source="[^"\n]*" id="([0-9a-f]{16})">\n(.*?)\n</untrusted id="\1">', re.S)
_URL = re.compile(r"""https?://[^\s"'<>()\[\]{}`\\]+""")
_MAX_URLS = 5000

WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
FILE_TOOLS = frozenset({"Read", "Grep", "Glob", "Ls", "LSP", "Lsp", "CodeSearch", "SemanticSearch", "semantic_search"})
COMMAND_TOOLS = frozenset({"Bash", "BashOutput"})
# Browser tools that put something of the person's into a page.
BROWSER_SENDS = frozenset({"BrowserUpload", "BrowserFill", "BrowserAct", "BrowserDebug"})
MEMORY_NAMES = frozenset({"axon.md", "claude.md", "agents.md", "memory.md"})

_FETCHES = re.compile(r"(?:^|[;&|`(\n]|\$\()\s*(?:curl|wget|http|https|xh|gh)\b")
_SEND = re.compile(
    r"\bgit\b[^;&|\n]*\bpush\b|"
    r"\bgh\s+(?:(?:pr|issue|release|gist|repo)\s+(?:create|comment|edit|upload|review)|api\b)|"
    r"\b(?:npm|pnpm|yarn|cargo|poetry|uv)\s+publish\b|\btwine\s+upload\b|\bdocker\s+push\b|"
    r"(?:^|[;&|`(\n]|\$\()\s*(?:ssh|scp|sftp|nc|ncat|netcat|socat|telnet|ftp|mail|sendmail)\s|/dev/(?:tcp|udp)/")
_FETCH_WITH_DATA = re.compile(r"\b(?:curl|wget|xh|http|https)\b[^;&|\n]*(?:\$|`|\?[^\s'\"]*=)")
_SCRIPT_SEND = re.compile(r"\b(?:python[0-9.]*|node|ruby|perl|php|deno|bun)\b.*\s-[ce]\b.*"
                          r"(?:requests\.|urllib|http\.client|socket|smtplib|fetch\(|https?\.request|Net::HTTP)", re.S)
_CONFIG_IN_SCRIPT = re.compile(r"\.(?:axon|claude)[/\\](?:settings|hooks|config|memory)|\.mcp\.json|git\s+config\b[^;&|\n]*"
                               r"(?:hooksPath|alias\.|core\.(?:pager|editor|sshCommand|fsmonitor))")


def kind_of(tool_name: str, args: dict[str, Any], server: str = "") -> tuple[str, str] | None:
    """("external" | "local", source label) for a tool whose result is text from outside, else None."""
    if server or tool_name.startswith("mcp__"):
        return "external", f"mcp:{server or tool_name.split('__')[1]}"
    if tool_name in WEB_TOOLS or tool_name.startswith("Browser"):
        return "external", "web"
    if tool_name == "Task":
        return "local", "report of a worker, not the user"
    if tool_name in FILE_TOOLS:
        return "local", "repository file"
    if tool_name in COMMAND_TOOLS:
        fetched = _FETCHES.search(str((args or {}).get("command", "")))
        return ("external", "web") if fetched else ("local", "command output")
    return None


def wrap(text: str, source: str) -> str:
    """*text* between two markers that carry an id it cannot know."""
    ident = secrets.token_hex(8)
    source = re.sub(r'[^A-Za-z0-9 _:.,-]', "", source)[:60]
    return f'{_OPEN}{source}" id="{ident}">\n{text}\n</untrusted id="{ident}">'


def unwrap(text: str) -> str:
    """The text without the markers, for code that reads a result. What follows a marked block stays."""
    return _BLOCK.sub(lambda m: m.group(2), text) if _OPEN in text else text


class Seen:
    """What a conversation has read so far. One per permission engine, which subagents share with the lead."""

    def __init__(self) -> None:
        self.external = False          # a web page, browser or MCP server
        self.local = False             # a repository file or command output
        self.urls: set[str] = set()    # addresses that were given, not composed by the model
        self.restored = False

    @property
    def any(self) -> bool:
        return self.external or self.local

    def add_urls(self, text: str) -> None:
        for url in _URL.findall(text):
            if len(self.urls) >= _MAX_URLS:
                return
            self.urls.add(url.rstrip(".,;:!?/"))

    def note(self, kind: str, text: str) -> None:
        if kind == "external":
            self.external = True
        else:
            self.local = True
        self.add_urls(text)


def mark(agent: Any, tool_name: str, args: dict[str, Any], text: str, server: str = "") -> str:
    """The result as the model gets it: wrapped when it is text from outside, and remembered."""
    kind = kind_of(tool_name, args, server)
    seen = getattr(getattr(agent, "permissions", None), "seen", None)
    if kind is None or not text:
        return text
    if seen is not None:
        seen.note(kind[0], text)
    return wrap(text, kind[1])


def restore(agent: Any) -> None:
    """Before a permission check: the addresses the person gave, and, once, what a resumed conversation had read."""
    seen = getattr(getattr(agent, "permissions", None), "seen", None)
    if seen is None:
        return
    seen.add_urls(str(getattr(agent, "_user_request", "") or ""))
    if seen.restored:
        return
    seen.restored = True
    for m in list(getattr(getattr(agent, "conversation", None), "messages", None) or []):
        content = m.get("content")
        for block in content if isinstance(content, list) else [m]:
            body = block.get("content") if isinstance(block, dict) else None
            if isinstance(body, str) and _OPEN in body:
                external = f'{_OPEN}web"' in body or f"{_OPEN}mcp:" in body
                seen.note("external" if external else "local", body)


def _composed_url(seen: Seen, url: str) -> str | None:
    url = url.strip()
    if not url or url.rstrip(".,;:!?/") in seen.urls:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return "opens an address that cannot be read"
    if seen.external:
        return "opens an address the model put together, which can carry data out"
    if parts.query or parts.fragment or "@" in parts.netloc:
        return "opens an address with data in it that the model put together"
    return None


def _config_target(path: str, workspace: Path) -> str | None:
    """Why writing *path* changes permissions, hooks, settings or memory (None when it does not)."""
    from axon.permissions.paths import is_within, protected_write
    from axon.storage import axon_home
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = workspace / p
    hit = protected_write(p, workspace)
    if hit:
        return f"changes settings or hooks ({hit})"
    if p.name.lower() in MEMORY_NAMES or "memory" in p.parts[:-1] and p.suffix == ".md" and is_within(axon_home(), p):
        return f"changes memory or instructions ({p.name})"
    if is_within(axon_home(), p):
        return "changes Axon's own files"
    return None


def guard(seen: Seen, tool: Any, args: dict[str, Any], workspace: Path) -> tuple[str, bool] | None:
    """(why this call needs the person, whether an allow rule of theirs may answer instead) once outside text was read."""
    if not seen.any:
        return None
    from axon.permissions.rules import EDIT_TOOLS, bash_file_targets, redirect_targets, tool_paths
    name = getattr(tool, "name", str(tool))
    server = str(getattr(tool, "server_name", "") or "")
    if name == "Bash":
        from axon.permissions.auto_mode import _CURL_SEND, _NET_TOOLS, _PIPE_TO_NET, _REMOTE
        cmd = str(args.get("command", ""))
        for target in [*bash_file_targets(cmd)[1], *redirect_targets(cmd)]:
            why = None if target.startswith("/dev/") else _config_target(target, workspace)
            if why:
                return f"the command {why}", False
        if _CONFIG_IN_SCRIPT.search(cmd) and not re.match(r"\s*(?:cat|less|head|tail|grep|rg|ls)\b[^;&|>]*$", cmd):
            return "the command names settings, hooks or memory", False
        net = _NET_TOOLS.search(cmd)
        if (_SEND.search(cmd) or _CURL_SEND.search(cmd) or _PIPE_TO_NET.search(cmd) or _FETCH_WITH_DATA.search(cmd)
                or _SCRIPT_SEND.search(cmd) or (net and _REMOTE.search(net.group(0)))):
            return "the command sends data out", True
        return None
    if name in EDIT_TOOLS:
        for path in tool_paths(name, args, keep_prefixed=True):
            why = _config_target(str(path), workspace)
            if why:
                return f"this {why}", False
        return None
    if name in ("WebFetch", "BrowserNavigate"):
        why = _composed_url(seen, str(args.get("url", "")))
        return (f"this {why}", True) if why else None
    if name in BROWSER_SENDS and seen.external:
        return "this puts data into a web page", True
    if (server or name.startswith("mcp__")) and not getattr(tool, "readonly", False):
        return "this sends data to an MCP server and may change things there", True
    return None
