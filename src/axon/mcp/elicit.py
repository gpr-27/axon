"""
MCP elicitation in the terminal: a server can ask you for structured input mid-task.

* form mode: the server describes a flat form (``requestedSchema``); you fill in each field, then accept,
  decline or cancel;
* url mode: the server wants you to finish something in a browser (sign-in); you choose whether to open
  the link.

Dialogs only appear in an interactive session. In ``-p`` and SDK runs an ``Elicitation`` hook can still answer;
without one the request is cancelled. The texts come from the server (and from mails and events of other people): they are
shown without control characters, and nothing typed before the question appeared can answer it.
"""
from __future__ import annotations

import contextlib
import re
import sys
import threading
import time
import webbrowser
from typing import Any, Callable, Iterator

_dialog_lock = threading.Lock()
MAX_URL_CHARS = 8000   # Claude Code's cap on a URL passed to the system URL handler (escaped, 4x for specials)


def dialog_open() -> bool:
    return _dialog_lock.locked()


def no_terminal_elicitation(server: str, params: dict[str, Any]) -> dict[str, Any]:
    """Nobody can answer here (``-p``, SDK): reached only when no Elicitation hook answered."""
    return {"action": "cancel", "nobody": True}


def _ask(prompt: str) -> str:
    """One typed line. A terminal is read key by key: Ctrl-C then ends the question and not only the turn behind it."""
    from axon import platform as plat
    if not plat.is_interactive():
        return input(prompt)
    from axon.ui.fullscreen import Screen
    return Screen.read_line(None, prompt)  # type: ignore[arg-type]  # it reads the line without the screen object


@contextlib.contextmanager
def _keyboard() -> Iterator[None]:
    """The spinner and the box for the next message stop while the question is open, as for a permission prompt."""
    from axon.ui import live_status
    from axon.ui.in_flight import paused
    from axon.ui.render import pause_spinners
    with pause_spinners(), paused(), live_status.waiting("user", what="your answer"):
        yield


def _plain(text: Any) -> str:
    """The server's words without anything that could move, hide or colour what stands on the screen."""
    from axon.ui.approve import _clean
    return _clean(text)


def _pick(label: str, options: list[str], optional: bool) -> str | None:
    """One of the options with the arrow keys: the option, "" for none of them, None when cancelled."""
    from axon.ui.picker import choose
    rows = [(" ".join(_plain(o).split()), o) for o in options]
    return choose([*rows, *([("(leave empty)", "")] if optional else [])], title=label)


def _coerce(field: dict[str, Any], raw: str) -> Any:
    kind = field.get("type", "string")
    if kind == "boolean":
        low = raw.strip().lower()
        if low in ("y", "yes", "true", "1"):
            return True
        if low in ("n", "no", "false", "0"):
            return False
        raise ValueError("answer yes or no")
    if kind == "integer":
        return int(raw)
    if kind == "number":
        return float(raw)
    if kind == "array":
        return [p.strip() for p in raw.split(",") if p.strip()]
    if field.get("enum") and raw not in [str(e) for e in field["enum"]]:
        raise ValueError("choose one of: " + ", ".join(str(e) for e in field["enum"]))
    return raw


def _escaped_len(url: str) -> int:
    return sum(4 if c in "%&'\"\\ $`;|<>()*?[]{}!#" else 1 for c in url)


def terminal_elicitation(server: str, params: dict[str, Any], *, ask: Callable[[str], str] | None = None,
                         opener: Callable[[str], Any] | None = None,
                         out: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Answer one ``elicitation/create`` request. Returns {"action": accept|decline|cancel, "content": {...}}."""
    from axon import platform as plat
    from axon.ui.approve import _SETTLE_SECONDS
    live = ask is None and plat.is_interactive()          # a person at the keyboard, and not a test or a pipe
    ask = ask or _ask
    say = out or (lambda m: print(m, file=sys.stderr if not sys.stdout.isatty() else sys.stdout))
    mode = params.get("mode") or "form"
    message = re.sub(r"\*\*(.+?)\*\*", r"\1", _plain(params.get("message") or ""))
    with _dialog_lock, _keyboard() if live else contextlib.nullcontext():
        try:
            say(f"\n  MCP server '{server}' asks for input:")
            for line in message.splitlines():
                say(f"  {line.rstrip()}")
            if live:                                      # what was typed for the next message must not answer this
                time.sleep(_SETTLE_SECONDS)
                plat.flush_input()
            if mode == "url":
                url = str(params.get("url") or "")
                say(f"  {_plain(url)}")
                if not url.startswith(("http://", "https://")) or url != _plain(url):
                    return {"action": "decline"}
                if _escaped_len(url) > MAX_URL_CHARS:
                    say("  (that link is too long to open from here; declining)")
                    return {"action": "decline"}
                answer = ask("  Open this link in your browser? [y/N/c=cancel]: ").strip().lower()
                if answer in ("c", "cancel"):
                    return {"action": "cancel"}
                if answer not in ("y", "yes"):
                    return {"action": "decline"}
                try:
                    (opener or webbrowser.open)(url)
                except Exception:
                    say("  Could not open a browser; open the link manually.")
                return {"action": "accept"}
            schema = params.get("requestedSchema") or {}
            props = schema.get("properties") if isinstance(schema, dict) else None
            required = set(schema.get("required") or []) if isinstance(schema, dict) else set()
            content: dict[str, Any] = {}
            for key, field in (props or {}).items():
                field = field if isinstance(field, dict) else {}
                label = " ".join(_plain(field.get("title") or key).split())
                hint = f" ({' '.join(_plain(field['description']).split())})" if field.get("description") else ""
                options = [str(e) for e in field.get("enum") or []]
                opts = f" [{_plain('/'.join(options))}]" if options else ""
                default = field.get("default")
                suffix = f" [default: {_plain(default)}]" if default is not None else ("" if key in required else " (optional)")
                if options and live:
                    picked = _pick(label + hint + suffix, options, key not in required)
                    if picked is None:
                        return {"action": "cancel"}
                    if picked:
                        content[key] = picked
                        say(f"  {label} {_plain(picked)}")
                    if len(props or {}) == 1:             # one choice is the whole answer: no second question about it
                        return {"action": "accept", "content": content}
                    continue
                while True:
                    raw = ask(f"  {label}{hint}{opts}{suffix}: ").strip()
                    if raw.lower() in ("/cancel", "cancel"):
                        return {"action": "cancel"}
                    if not raw:
                        if default is not None:
                            content[key] = default
                            break
                        if key in required:
                            say("    this field is required")
                            continue
                        break
                    try:
                        content[key] = _coerce(field, raw)
                        break
                    except ValueError as e:
                        say(f"    {e}")
            choice = ask("  Submit? [Y/n/c=cancel]: ").strip().lower()
            if choice in ("c", "cancel"):
                return {"action": "cancel"}
            if choice in ("n", "no"):
                return {"action": "decline"}
            return {"action": "accept", "content": content}
        except (EOFError, KeyboardInterrupt):
            return {"action": "cancel"}
        finally:
            if live:
                say("")                                       # what happens next is a block of its own


def _choices(field: dict[str, Any]) -> dict[str, Any]:
    """The fixed choices of a field: {what the server calls it: the value it wants back}."""
    titled = [o for o in field.get("oneOf") or [] if isinstance(o, dict) and "const" in o]
    values = [o["const"] for o in titled] or list(field.get("enum") or [])
    names = [str(n) for n in ([o.get("title") or o["const"] for o in titled] or field.get("enumNames") or [])]
    if len(names) != len(values) or len(set(names)) != len(names):      # two choices with one name: show the values
        names = [str(v) for v in values]
    return dict(zip(names, values))


def _in_words(handler: Callable[[str, dict[str, Any]], dict[str, Any]], server: str, params: dict[str, Any]) -> dict[str, Any]:
    """Ask with the names of the choices ("Allow once") and answer with the values behind them ("ALLOW_ONCE")."""
    schema = params.get("requestedSchema")
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(schema, dict) or not isinstance(props, dict):
        return handler(server, params)
    choices = {key: found for key, field in props.items() if isinstance(field, dict) and (found := _choices(field))}
    shown = {key: {**field, "enum": list(choices[key])} if key in choices else field for key, field in props.items()}
    for key, found in choices.items():
        if "default" in shown[key]:
            shown[key]["default"] = next((n for n, v in found.items() if v == shown[key]["default"]), None)
    answer = handler(server, {**params, "requestedSchema": {**schema, "properties": shown}})
    if isinstance(answer.get("content"), dict):
        answer = {**answer, "content": {k: choices[k].get(str(v), v) if k in choices else v for k, v in answer["content"].items()}}
    return answer


def with_hooks(handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Wrap an elicitation handler with the Elicitation / ElicitationResult hook events.

    ``Elicitation`` runs before the dialog: a hook that blocks, or answers ``action``/``content`` itself,
    replaces the dialog. ``ElicitationResult`` runs after the user (or that hook) answered and may override
    the answer. Without a session (no active HookManager) the handler is called as is."""
    def wrapped(server: str, params: dict[str, Any]) -> dict[str, Any]:
        from axon.hooks.manager import fire
        payload = {"mcp_server_name": server, "message": params.get("message", ""), "mode": params.get("mode") or "form",
                   "url": params.get("url"), "requested_schema": params.get("requestedSchema")}
        pre = fire("Elicitation", payload)
        if pre is not None and (pre.blocked or pre.action):
            answer: dict[str, Any] = {"action": pre.action or "decline"}
            if pre.content is not None and answer["action"] == "accept":
                answer["content"] = pre.content
        else:
            answer = _in_words(handler, server, params)
        post = fire("ElicitationResult", {**payload, "action": answer.get("action"), "content": answer.get("content")})
        if post is not None:
            if post.blocked:
                return {"action": "decline"}
            if post.action:
                answer = {"action": post.action, **({"content": post.content} if post.content is not None else {})}
        return answer
    return wrapped
