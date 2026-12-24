"""The chat in the app, round two: actions on messages (copy, edit and resend, regenerate, bookmark, branch), search
inside a chat, bookmarks, and the one dialog that exports or shares a chat.

* ``handle_get`` / ``handle_post``: the ``/api/chatx/*`` routes (called by ``dash_api`` after its Host, cookie, Origin
  and CSRF checks). They reuse ``/rewind`` (``session_cmds.apply_rewind``), ``/branch`` (``chat_fork``) and the
  export/share code in ``chat_export``; nothing here keeps its own copy of those.
* ``share_preview``: the Share dialog's preview (``dashboard._share_preview`` calls it for a chat).
* ``apply_rewinds``: drops from a replayed event log the turns a rewind removed.
* ``JS_CHATX`` / ``CHATX_CSS``: the page script and style, appended to the app's.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axon.features import chat_export as cx
from axon.features.dash_common import DashError
from axon.features.dash_feed_css import FEED_CSS

if TYPE_CHECKING:  # pragma: no cover
    from axon.features.dashboard import DashServer

REWIND_MODES = ("conversation", "code_and_conversation")
MAX_QUERY = 200


def _s(body: dict[str, Any], key: str, limit: int = 300) -> str:
    v = body.get(key, "")
    if not isinstance(v, str):
        raise DashError(f"'{key}' must be a string")
    if len(v) > limit:
        raise DashError(f"'{key}' is too long", 413)
    return v


def _num(v: Any, name: str) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise DashError(f"'{name}' must be a number")
    try:
        return int(v)
    except (TypeError, ValueError):
        raise DashError(f"'{name}' must be a number") from None


def _redact(text: str) -> str:
    from axon.features.dashboard import redact_text
    return redact_text(text)


# ── the saved chat ───────────────────────────────────────────────────────────

def _load(srv: "DashServer", sid: str) -> tuple[Any, Any]:
    from axon.features.dashboard import load_transcript
    ref = srv.index.lookup(sid)
    try:
        return ref, load_transcript(ref.path)
    except OSError:
        raise DashError("session not found", 404) from None


def _prompt_times(srv: "DashServer", ref: Any) -> dict[int, int]:
    """round(ts, 5) -> prompt number, for the prompts still in the conversation (a rewind or a rolled-back turn drops some)."""
    from axon.session.store import SessionStore
    ws = Path(ref.workspace) if ref.workspace and Path(ref.workspace).is_dir() else srv.workspace
    try:
        times = SessionStore(ws, session_dir=ref.path.parent.parent).user_message_times(ref.id)
    except Exception:
        times = []
    return {round(t, 5): n + 1 for n, t in enumerate(times) if t}


def message_map(srv: "DashServer", sid: str) -> dict[str, Any]:
    ref, tr = _load(srv, sid)
    turns = cx.turns_of(tr.entries, _prompt_times(srv, ref))
    rows = [{"id": b["id"], "kind": b["kind"], "n": b["n"], "ts": b["ts"], "snippet": b.get("snippet", ""),
             "note": b.get("note", ""), "created": b.get("created")} for b in cx.live_bookmarks(ref.path.parent, turns)]
    live = {(b["kind"], b["n"]): b["id"] for b in rows}
    out = []
    for t in turns:
        out.append({"n": t["n"], "prompt": t["prompt"], "ts": t["ts"], "removes": t["removes"],
                    "text": _redact(" ".join(t["user"].split())[:160]), "has_reply": t["reply_ts"] is not None,
                    "reply_ts": t["reply_ts"], "reply": _redact(" ".join(" ".join(t["reply"]).split())[:160]),
                    "bookmark": live.get(("assistant", t["n"]))})
    return {"session": sid, "turns": out, "bookmarks": rows}


def message_text(srv: "DashServer", sid: str, n: int, which: str) -> dict[str, Any]:
    ref, tr = _load(srv, sid)
    turns = cx.turns_of(tr.entries, {})
    if not 0 <= n < len(turns):
        raise DashError("no such message", 404)
    t = turns[n]
    text = t["user"] if which == "user" else "\n\n".join(t["reply"])
    return {"text": _redact(text[:2_000_000]), "n": n, "which": which}


def search_chat(srv: "DashServer", sid: str, q: str) -> dict[str, Any]:
    _ref, tr = _load(srv, sid)
    return cx.search_items(cx.items_from_entries(tr.entries), q[:MAX_QUERY])


# ── bookmarks ────────────────────────────────────────────────────────────────

def add_bookmark(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    sid = _s(body, "session")
    ref, tr = _load(srv, sid)
    n, kind = _num(body.get("n"), "n"), "user" if body.get("kind") == "user" else "assistant"
    turns = cx.turns_of(tr.entries, {})
    if not 0 <= n < len(turns):
        raise DashError("no such message", 404)
    t = turns[n]
    ts = t["ts"] if kind == "user" else t["reply_ts"]
    if not isinstance(ts, (int, float)):
        raise DashError("That reply is not saved yet. Bookmark it when the turn has finished.", 409)
    snippet = t["user"] if kind == "user" else " ".join(t["reply"])
    try:
        row, created = cx.add_bookmark(ref.path.parent, ts, kind, snippet, _s(body, "note", 200) if body.get("note") else "", _redact)
    except ValueError as e:
        raise DashError(str(e), 409) from None
    return {"bookmark": row, "created": created}


def remove_bookmark(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    ref = srv.index.lookup(_s(body, "session"))
    return {"ok": cx.remove_bookmark(ref.path.parent, _s(body, "id", 64))}


# ── rewind ───────────────────────────────────────────────────────────────────

def _rewindable(srv: "DashServer", sid: str) -> Any:
    rt = srv.runtime(sid, create=True)
    if rt is None:
        raise DashError("no such session", 404)
    if rt.external:
        raise DashError("This chat is open in a terminal, so it is rewound there with /rewind.", 409)
    bind = getattr(rt.agent, "_bind_checkpoints", None)       # a chat resumed from disk has not loaded its checkpoints until a turn runs
    if callable(bind):
        bind()
    return rt


def _point(rt: Any, prompt: int) -> tuple[Any, list[str]]:
    """(the rewind point, every file Axon edited from that prompt on: a code restore puts all of them back)."""
    from axon.commands.session_cmds import rewind_points
    pts = rewind_points(rt.agent)
    pt = next((p for p in pts if p.index == prompt), None)
    if pt is None:
        raise DashError("That message is no longer in the conversation. Reload the chat.", 404)
    return pt, sorted({f for p in pts if p.index >= prompt for f in p.files})


def rewind_preview(srv: "DashServer", sid: str, prompt: int) -> dict[str, Any]:
    rt = _rewindable(srv, sid)
    pt, touched = _point(rt, prompt)
    msg = rt.agent.conversation.messages[pt.message_index]
    content = msg.get("content") if isinstance(msg, dict) else None
    attach = isinstance(content, list) and any(isinstance(b, dict) and b.get("type") not in ("text", None) for b in content)
    ws = str(rt.workspace)
    names = []
    for f in touched:
        try:
            names.append(os.path.relpath(f, ws) if f.startswith(ws) else f)
        except ValueError:
            names.append(f)
    clash: list[str] = []
    cp = getattr(rt.agent, "checkpoints", None)
    if cp is not None and pt.ts:
        from axon.commands.session_cmds import _code_conflicts
        try:
            clash = _code_conflicts(cp, pt.ts)
        except Exception:
            clash = []
    return {"prompt": pt.index, "text": _redact(pt.prompt[:300]), "files": names[:200], "files_changed": len(touched),
            "conflicts": clash[:50],
            "messages_after": len(rt.agent.conversation.messages) - pt.message_index, "busy": rt.busy, "attachment": attach,
            "can_restore_files": bool(getattr(rt.agent, "checkpoints", None)) and bool(pt.ts)}


def rewind(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    from axon.commands.session_cmds import apply_rewind
    sid, prompt = _s(body, "session"), _num(body.get("prompt"), "prompt")
    mode = _s(body, "mode", 40)
    if mode not in REWIND_MODES:
        raise DashError("mode must be conversation or code_and_conversation")
    rt = _rewindable(srv, sid)
    if rt.busy:
        raise DashError("Axon is working. Stop the turn first, then rewind.", 409)
    pt, _touched = _point(rt, prompt)
    cut = None
    log = rt.event_log()
    if log is not None and pt.ts:
        ev = [r for r in log.read(0, 1_000_000) if r.get("type") == "user" and float(r.get("ts") or 0) <= pt.ts + 0.001]
        cut = ev[-1]["seq"] if ev else None
    from axon.commands.session_cmds import RewindConflict
    try:
        res = apply_rewind(rt.agent, prompt, mode, force=body.get("overwrite") is True)
    except RewindConflict as e:                # files changed outside Axon: nothing was touched, and the page says which
        raise DashError(str(e), 409) from None
    except ValueError as e:
        raise DashError(str(e), 404) from None
    rt.hub.emit("rewound", {"prompt": prompt, "mode": mode, "cut_seq": cut, "client": _s(body, "client", 40) if body.get("client") else ""})
    return {"ok": True, "removed": res["removed"], "reverted": [_redact(str(x)) for x in res["reverted"]], "session": rt.session_id}


def apply_rewinds(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The replayed events without the turns a later ``rewound`` event removed."""
    cuts = [(int(r["seq"]), int(r["data"]["cut_seq"])) for r in events
            if r.get("type") == "rewound" and isinstance(r.get("data"), dict) and isinstance(r["data"].get("cut_seq"), int)]
    if not cuts:
        return events
    drop = [(c, s) for s, c in cuts]
    return [r for r in events if not any(a <= int(r.get("seq", 0)) < b for a, b in drop)]


# ── sharing and exporting ────────────────────────────────────────────────────

def share_preview(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    """Build the file for the Share dialog: secrets removed and counted, tool details optional, kept in memory for the
    preview and the download. Nothing is written to disk and nothing is sent anywhere."""
    from axon.features.dashboard import GIST_MAX_BYTES, redact_text
    ref, tr = _load(srv, str(body.get("id", "")))
    fmt = str(body.get("format") or "html")
    if fmt not in cx.FORMATS:
        raise DashError("format must be md, html, pdf or json")
    tools = body.get("tools") is not False
    title = tr.title or (ref.meta.first_prompt if ref.meta else ref.id)
    out = cx.build(cx.items_from_entries(tr.entries), {"id": ref.id, "title": title, "model": tr.model}, fmt, tools, True, redact_text)
    name = re.sub(r"[^A-Za-z0-9_.\-]", "_", out["filename"])
    sha = srv.store_export(name, out["content"])
    size = len(out["content"].encode("utf-8"))
    return {"filename": name, "sha256": sha, "bytes": size, "content": out["content"], "format": fmt, "tools": tools,
            "redacted": out["redacted"], "messages": out["messages"], "mime": out["mime"],
            "gh": bool(shutil.which("gh")), "gist_ok": size <= GIST_MAX_BYTES,
            "gist_note": "" if size <= GIST_MAX_BYTES else "Too large for a gist (1 MB limit). Download it instead."}


MIME_BY_EXT = {".html": "text/html; charset=utf-8", ".md": "text/markdown; charset=utf-8", ".json": "application/json; charset=utf-8"}


# ── routes ───────────────────────────────────────────────────────────────────

def handle_get(srv: "DashServer", route: str, qs: dict[str, str]) -> Any:
    sid = qs.get("session", "")
    if route == "/api/chatx/map":
        return message_map(srv, sid)
    if route == "/api/chatx/message":
        return message_text(srv, sid, _num(qs.get("n"), "n"), "user" if qs.get("which") == "user" else "reply")
    if route == "/api/chatx/search":
        return search_chat(srv, sid, qs.get("q", ""))
    if route == "/api/chatx/rewind_preview":
        return rewind_preview(srv, sid, _num(qs.get("prompt"), "prompt"))
    raise DashError("not found", 404)


def handle_post(srv: "DashServer", route: str, body: dict[str, Any]) -> Any:
    if route == "/api/chatx/bookmark":
        return add_bookmark(srv, body)
    if route == "/api/chatx/bookmark/remove":
        return remove_bookmark(srv, body)
    if route == "/api/chatx/rewind":
        return rewind(srv, body)
    raise DashError("not found", 404)


# ── the page ─────────────────────────────────────────────────────────────────

CHATX_CSS = web_file("css/chatx.css")
CHATX_CSS += FEED_CSS

JS_CHATX = web_file("js/chatx.js")

from axon.features.dash_js_goal import GOAL_CSS, JS_GOAL  # noqa: E402  (the done-when goal block and chip)

CHATX_CSS += GOAL_CSS
from axon.features.dash_js_budget import BUDGET_CSS, JS_BUDGET  # noqa: E402  (spend-cap chip and notify alerts)
CHATX_CSS += BUDGET_CSS
JS_CHATX += JS_GOAL
JS_CHATX += JS_BUDGET
