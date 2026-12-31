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
import shlex
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

_OPEN = '<untrusted source="'
_BLOCK = re.compile(r'<untrusted source="[^"\n]*" id="([0-9a-f]{16})">\n(.*?)\n</untrusted id="\1">', re.S)
_URL = re.compile(r"""https?://[^\s"'<>()\[\]{}`\\]+""")
_MAX_URLS = 5000

WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
FILE_TOOLS = frozenset({"Read", "Grep", "Glob", "Ls", "LSP", "Lsp", "CodeSearch", "SemanticSearch", "semantic_search"})
COMMAND_TOOLS = frozenset({"Bash", "BashOutput"})
# Browser tools that put something of the person's into a page.
BROWSER_SENDS = frozenset({"BrowserUpload", "BrowserFill", "BrowserAct"})
MEMORY_NAMES = frozenset({"axon.md", "claude.md", "agents.md", "memory.md"})

_FETCHES = re.compile(r"(?:^|[;&|`(\n]|\$\()\s*(?:curl|wget|http|https|xh|gh)\b")
_CONFIG_IN_SCRIPT = re.compile(r"\.(?:axon|claude)[/\\](?:settings|hooks|config|memory)|\.mcp\.json")
_CONFIG_KEYS = re.compile(r"(?i)^(?:core\.(?:hookspath|pager|editor|sshcommand|fsmonitor)|alias\.)")
_SCRIPT_SEND = re.compile(r"requests\.(?:post|put|patch|delete)|urlopen|\.sendall|\.connect\(|smtplib|fetch\(|https?\.request|Net::HTTP")
_SECRET_IN_URL = re.compile(r"AKIA|sk-[A-Za-z0-9]|ghp_|github_pat_|xox[abp]-|glpat-|AIza|AQ\.[0-9A-Za-z_-]{30}")
_LOCAL_HOST = re.compile(r"(?:localhost|127(?:\.\d+){3}|0\.0\.0\.0|\[?::1\]?)(?::\d+)?")
_REMOTE_PATH = re.compile(r"(?:[\w.-]+@)?[\w.-]{2,}::?(?!\\)\S*|\w+://\S+")
_INTERPRETER = re.compile(r"(?:python[0-9.]*|node|nodejs|ruby|perl|php|deno|bun)")
_SHELL = re.compile(r"(?:ba|z|da|k|fi)?sh")
# Programs that only run the command that follows them: (flags that take a value, leading words that are not the command).
_PREFIXES = {"env": ("-u", "-C", "-S"), "sudo": ("-u", "-g", "-h", "-p", "-C", "-D"), "doas": ("-u", "-C"), "nice": ("-n",),
             "timeout": ("-s", "-k"), "nohup": (), "time": (), "command": (), "exec": (), "builtin": (), "setsid": (),
             "stdbuf": ("-i", "-o", "-e"), "xargs": ("-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a")}


def _programs(cmd: str, depth: int = 0) -> list[tuple[str, list[str], bool]]:
    """(program, arguments, fed by xargs) of every simple command in a shell line, looking through ``env``, ``timeout``,
    ``sudo``, ``xargs``, ``sh -c``, ``eval`` and ``echo ... | sh``."""
    from axon.permissions.rules import all_subcommands, bare_simple_command
    found: list[tuple[str, list[str], bool]] = []
    for part in all_subcommands(cmd):
        text = bare_simple_command(part).strip().lstrip("({ ").rstrip(") ")
        try:
            words = shlex.split(text, comments=True)
        except ValueError:
            words = text.split()
        fed = False
        while words:
            name = words[0].replace("\\", "/").rsplit("/", 1)[-1]
            if re.match(r"[A-Za-z_]\w*=", words[0]):
                words = words[1:]
                continue
            if name not in _PREFIXES:
                break
            fed = fed or name == "xargs"
            valued, words = _PREFIXES[name], words[1:]
            while words and words[0].startswith("-"):
                words = words[2 if words[0] in valued else 1:]
            if name == "timeout":
                words = words[1:]                  # the time limit
        if not words:
            continue
        name, args = words[0].replace("\\", "/").rsplit("/", 1)[-1], words[1:]
        found.append((name, args, fed))
        if depth < 3:
            if name == "find":
                for i, a in enumerate(args):
                    if a in ("-exec", "-execdir", "-ok", "-okdir"):
                        run = args[i + 1:]
                        run = run[:next((j for j, w in enumerate(run) if w in (";", "+")), len(run))]
                        inner = _programs(shlex.join(run), depth + 1)
                        found += [(n, v, f or "{}" in run) for n, v, f in inner]     # {} is a file of the person's
            elif _SHELL.fullmatch(name):
                at = next((i for i, a in enumerate(args) if a.startswith("-") and a.endswith("c")), None)
                if at is not None and at + 1 < len(args):
                    found += _programs(args[at + 1], depth + 1)
            elif name == "eval":
                found += _programs(" ".join(args), depth + 1)
    if depth < 3 and any(_SHELL.fullmatch(n) and all(a.startswith("-") for a in a_) for n, a_, _f in found):
        for name, args, _fed in list(found):
            if name in ("echo", "printf"):
                found += _programs(" ".join(args), depth + 1)
    return found


def _local_url(url: str) -> bool:
    host = url.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0]
    return bool(_LOCAL_HOST.fullmatch(host.rsplit("@", 1)[-1]))


def _git_sends(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source") else 1
    if i >= len(args):
        return False
    verb, rest = args[i], args[i + 1:]
    if verb in ("push", "send-email"):
        return True
    return verb in ("fetch", "pull", "ls-remote", "clone") and any(
        _REMOTE_PATH.fullmatch(a) and not _local_url(a) and not a.startswith("file:") for a in rest)


def _fetch_sends(name: str, args: list[str], fed: bool) -> bool:
    if fed:
        return True                                # what is sent comes from the pipe
    urls = [a for a in args if "://" in a or re.match(r"(?:localhost|\[::1\]|[\w.-]+\.[a-z]{2,}|(?:\d+\.){3}\d+)(?:[:/?]|$)", a)]
    if urls and all(_local_url(u) for u in urls):
        return False
    for i, a in enumerate(args):
        value = args[i + 1] if i + 1 < len(args) else ""
        if a.startswith("--"):
            flag, _, inline = a.partition("=")
            if flag.startswith(("--data", "--form", "--post", "--body", "--upload", "--user", "--password")) \
                    and flag != "--user-agent" or flag.startswith("--expand-") or flag in ("--url-query", "--variable", "--json", "--config", "--cookie", "--netrc", "--netrc-file"):
                return True
            if flag in ("--request", "--method") and (inline or value).upper() in ("POST", "PUT", "PATCH", "DELETE"):
                return True
            if flag == "--header" and re.search(r"^@|[$`]", inline or value):
                return True
        elif a.startswith("-") and name == "curl":
            cluster = a[1:]
            if re.match(r"[A-Za-z]*[dFTKbun]", cluster):
                return True
            if re.match(r"[A-Za-z]*X", cluster) and (cluster.split("X", 1)[1] or value).upper() in ("POST", "PUT", "PATCH", "DELETE"):
                return True
            if re.match(r"[A-Za-z]*H", cluster) and re.search(r"^@|[$`]", cluster.split("H", 1)[1] or value):
                return True
    return any(re.search(r"[$`]|\?[^=]*=|://[^/]*@", u) or _SECRET_IN_URL.search(u) for u in urls) \
        or any(re.search(r"[$`]", a) and ("/" in a or "." in a) for a in args)


# A command whose name is only known when it runs: ``$(echo curl) ...``, ``$CURL ...``.
_COMPUTED = re.compile(r"""(?:^|[;&|\n]|\b(?:then|do|else)\b)\s*                     # where a command starts
    (?:(?:sudo|env|nohup|time|command|exec|xargs(?:\s+-\S+)*)\s+)*                       # what may stand before it
    "?(?:\$\([^()]*\)|`[^`]*`|\$\{?\w+\}?)"?[ \t]+([^;&|\n]*)""", re.VERBOSE)
_SENDING = re.compile(r"@|://|^(?:-d|-F|-T|--data|--form|--upload-file)")


def _sends(cmd: str, programs: list[tuple[str, list[str], bool]]) -> bool:
    for m in _COMPUTED.finditer(cmd):
        args = m.group(1).split()
        if any(_SENDING.search(a) for a in args) and _fetch_sends("curl", args, False):
            return True
    for name, args, fed in programs:
        words = [a for a in args if not a.startswith("-")]
        if name == "git" and _git_sends(args):
            return True
        if name == "gh" and words and (words[0] == "api" or words[0] in ("pr", "issue", "release", "gist", "repo", "secret",
                                                                        "workflow", "variable")
                                       and len(words) > 1 and words[1] in ("create", "comment", "edit", "upload", "review",
                                                                           "set", "run", "merge")):
            return True
        if name in ("curl", "wget", "xh", "http", "https") and _fetch_sends(name, args, fed):
            return True
        if name in ("ssh", "scp", "sftp", "nc", "ncat", "netcat", "socat", "telnet", "ftp", "mail", "sendmail") \
                and (fed or any(not _LOCAL_HOST.fullmatch(w) and not w.isdigit() for w in words)):
            return True
        if name == "rsync" and any(_REMOTE_PATH.fullmatch(w) for w in words):
            return True
        if name in ("npm", "pnpm", "yarn", "cargo", "poetry", "uv") and words[:1] == ["publish"] \
                or name == "twine" and words[:1] == ["upload"] or name == "docker" and words[:1] == ["push"] \
                or name in ("aws", "gsutil", "gcloud") and any(w.startswith(("s3://", "gs://")) for w in words):
            return True
        if name in ("ping", "dig", "host", "nslookup") and any("$" in a or "`" in a for a in args):
            return True
        if _INTERPRETER.fullmatch(name) and (any(a in ("-c", "-e") for a in args) or "<<" in cmd) and _SCRIPT_SEND.search(cmd):
            urls = re.findall(r"https?://[^\s'\"]+", cmd)
            if not urls or not all(_local_url(u) for u in urls):
                return True
    return "/dev/tcp/" in cmd or "/dev/udp/" in cmd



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
        self.risky: dict[str, str] = {}    # ref -> name of the delete/buy/send buttons of pages that were read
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
        if tool_name.startswith("Browser"):
            from axon.features.browser_policy import risky_rows
            seen.risky.update(risky_rows(text))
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


def guard(seen: Seen, tool: Any, args: dict[str, Any], workspace: Path,
          skip: Callable[[str], bool] = lambda _target: False) -> tuple[str, bool] | None:
    """(why this call needs the person, whether an allow rule of theirs may answer instead) once outside text was read."""
    if not seen.any:
        return None
    from axon.permissions.rules import EDIT_TOOLS, bash_file_targets, redirect_targets, tool_paths
    name = getattr(tool, "name", str(tool))
    server = str(getattr(tool, "server_name", "") or "")
    if name == "Bash":
        cmd = str(args.get("command", ""))
        programs = _programs(cmd)
        folders = [workspace] + [workspace / Path(a[0]).expanduser() for n, a, _f in programs if n == "cd" and a]
        for target in [*bash_file_targets(cmd)[1], *redirect_targets(cmd)]:
            for folder in folders:
                why = None if target.startswith("/dev/") or skip(target) else _config_target(target, folder)
                if why:
                    return f"the command {why}", False
        for program, argv, _fed in programs:
            if program == "git" and "config" in argv and any(_CONFIG_KEYS.match(a) for a in argv):
                return "the command changes git settings that run programs", False
            if _INTERPRETER.fullmatch(program) and (any(a in ("-c", "-e") for a in argv) or "<<" in cmd) and _CONFIG_IN_SCRIPT.search(cmd):
                return "the command names settings, hooks or memory", False
        return ("the command sends data out", True) if _sends(cmd, programs) else None
    if name == "Git":
        from axon.permissions.rules import git_call
        verb, extra, _folder = git_call(args)
        return ("this git call sends data out", True) if _git_sends([verb, *extra]) else None
    if name in EDIT_TOOLS:
        for path in tool_paths(name, args, keep_prefixed=True):
            why = None if skip(str(path)) else _config_target(str(path), workspace)
            if why:
                return f"this {why}", False
        return None
    if name.startswith("Browser"):
        from axon.features.browser_policy import risk
        why = risk(seen, name, args)
        if why:
            return why, False
    if name in ("WebFetch", "BrowserNavigate"):
        why = _composed_url(seen, str(args.get("url", "")))
        return (f"this {why}", True) if why else None
    if name in BROWSER_SENDS and seen.external:
        return "this puts data into a web page", True
    if name == "BrowserDebug" and seen.external:          # it only reads, but errors and request addresses can hold private data
        return "this reads the page's errors and failed requests", True
    if (server or name.startswith("mcp__")) and not getattr(tool, "readonly", False):
        return "this sends data to an MCP server and may change things there", True
    return None
