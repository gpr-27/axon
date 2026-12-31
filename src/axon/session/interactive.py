"""
Interactive session management: /sessions listing, deletion, /resume, /branch and
rendering of a restored transcript.
"""
from __future__ import annotations

from pathlib import Path

import datetime
import re
import sys
from typing import TYPE_CHECKING, Any

from axon.session.store import SessionStore
from axon.tools.base import plural
from axon.ui.picker import pick
from axon.ui.theme import BOLD, DARK_SLATE, GOLD, MINT, ROSE, RST, SLATE, TEAL, WHITE, display_width, strip_ansi, term_width, truncate

if TYPE_CHECKING:
    from axon.agent.loop import Agent


def _typed_only(text: str) -> str:
    """``text`` without a terminal, "" in one (the menu offers the same choice)."""
    from axon.commands.common import typed_only
    return typed_only(text)


def _fmt_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _project_name(store: SessionStore) -> str:
    try:
        from axon.session.layout import project_name
        return project_name(store.workspace)
    except Exception:
        return store.workspace.name or str(store.workspace)


def handle_sessions_list(store: SessionStore) -> None:
    recent = store.list_recent(limit=None)
    trash = store.list_trash() if hasattr(store, "list_trash") else []
    if not recent:
        print(f"\n  {SLATE}No saved sessions for project {_project_name(store)} (store: {store.session_dir}).{RST}")
        if trash:
            print(f"  {SLATE}{plural(len(trash), 'deleted session')} in the trash: /restore lists them.{RST}")
        print()
        return

    from axon.ui.markdown import format_markdown
    table_lines = [
        f"### Saved Sessions · project {_project_name(store).replace('|', '/')}",
        "",
        "| Session | Updated | Title | Msgs | Tokens | Cost | |",
        "|---|---|---|---|---|---|---|",
    ]
    for meta in recent:
        flags = []
        if meta.session_id == store.active_session_id:
            flags.append("active")
        if meta.is_starred:
            flags.append("★")
        summary = meta.first_prompt.replace("|", "/")
        if meta.tags:
            summary += f" `#{meta.tags[0]}`"
        table_lines.append(
            f"| `{meta.session_id}` | {_fmt_ts(meta.created_at)} | {summary} | {meta.message_count} | "
            f"{meta.total_tokens:,} | ${meta.total_cost:.4f} | {' '.join(flags)} |"
        )
    total_spend = sum(m.total_cost for m in recent)
    total_tokens = sum(m.total_tokens for m in recent)
    table_lines += [
        "",
        f"**Total:** `${total_spend:.4f}` across `{len(recent)}` sessions (`{total_tokens:,}` tokens)",
        "",
        "> `/resume <id>` to switch · `/sessions delete <id>` moves to the trash · `/restore` brings it back"
        " · `←` opens the switcher",
    ]
    if trash:
        table_lines.append(f"> {plural(len(trash), 'deleted session')} in the trash (`/restore` to list)")
    print(format_markdown("\n".join(table_lines)))


def _match_session(ids: list[str], arg: str) -> tuple[str | None, list[str]]:
    if arg in ids:
        return arg, []
    matches = [s for s in ids if s.startswith(arg)] or [s for s in ids if arg in s]
    if len(matches) == 1:
        return matches[0], []
    return None, matches


def _match_title(recent: list[Any], arg: str) -> tuple[str | None, list[str]]:
    """Session whose title is *arg* (any case), else the one whose title contains it; several -> the candidates."""
    want = " ".join(arg.lower().split())
    titled = [(m.session_id, " ".join(str(getattr(m, "first_prompt", "") or "").lower().split())) for m in recent]
    matches = [sid for sid, t in titled if t == want] or [sid for sid, t in titled if want and want in t]
    if len(matches) == 1:
        return matches[0], []
    return None, matches


def forget_deleted_chat(agent: Any, before: str) -> bool:
    """The chat in memory was deleted (the store has opened a new one): start fresh, so that what was deleted is
    neither used nor saved again. True when it was."""
    if agent.session.active_session_id == before:
        return False
    agent.reset_for_new_session(agent.session.active_session_id)
    return True


def handle_session_delete(store: SessionStore, session_id: str = "", agent: Any = None) -> None:
    """Delete one session (id, unique prefix, or picker) or all with --all."""
    before = store.active_session_id
    _delete_sessions(store, session_id)
    if agent is not None and forget_deleted_chat(agent, before):
        print(f"  {SLATE}That was the chat you are in, so a new one is open.{RST}\n")


def _delete_sessions(store: SessionStore, session_id: str) -> None:
    recent = store.list_recent(limit=None)
    if not recent:
        print(f"\n  {SLATE}No saved sessions found to delete.{RST}\n")
        return

    clean_arg = session_id.strip()
    if clean_arg in ("--all", "-a", "all", "clear"):
        count = store.delete_all_sessions()
        print(f"\n  {MINT}✓ Moved {plural(count, 'session')} of this workspace to the trash.{RST} "
              f"{SLATE}{_typed_only('(/restore <id> brings one back)')}{RST}\n")
        return

    ids = [m.session_id for m in recent]
    chosen_id: str | None = None
    if clean_arg:
        chosen_id, candidates = _match_session(ids, clean_arg)
        if not chosen_id:
            if candidates:
                print(f"\n  {GOLD}'{clean_arg}' matches {len(candidates)} sessions - be more specific:{RST}")
                for c in candidates[:8]:
                    print(f"    {SLATE}{c}{RST}")
                print()
            else:
                print(f"\n  {ROSE}✗ Session not found: {clean_arg}{RST}\n")
            return
    else:
        from axon.ui import render
        picker_options = [f"{m.session_id}  ({m.first_prompt[:25]}{render.cost_note(m.total_cost)})" for m in recent]
        chosen = pick(picker_options, title="Select Session to Delete")
        if not chosen:
            print(f"\n  {SLATE}(Delete cancelled){RST}\n")
            return
        chosen_id = chosen.split()[0]

    if store.delete_session(chosen_id):
        print(f"\n  {MINT}✓ Moved session {BOLD}{chosen_id}{RST}{MINT} to the trash{RST} "
              f"{SLATE}(/restore {chosen_id} brings it back){RST}\n")
    else:
        print(f"\n  {ROSE}✗ Failed to delete session {chosen_id}{RST}\n")


def render_restored_conversation(conversation: Any, session_id: str, ledger: Any = None, path: Any = None, title: str = "") -> None:
    """Render a restored session like the live timeline, from its transcript file when available
    (every turn complete: thinking, tool calls and outputs, timings, cost), else from the messages."""

    msgs = getattr(conversation, "messages", [])
    if not msgs and not path:
        print(f"\n  {SLATE}(Restored session is empty){RST}\n")
        return

    width = max(40, term_width() - 4)
    in_tok = int(getattr(ledger, "total_input_tokens", 0) or 0) if ledger is not None else 0
    out_tok = int(getattr(ledger, "total_output_tokens", 0) or 0) if ledger is not None else 0
    tot_tok = in_tok + out_tok
    cost_val = float(getattr(ledger, "total_cost", 0.0) or 0.0) if ledger is not None else 0.0
    from axon.ui import render
    hdr_metrics = f" · {tot_tok:,} tokens" if tot_tok > 0 else ""

    size = f"{SLATE}· {plural(len(msgs), 'message')}{hdr_metrics}{RST}"
    name = truncate(f"{BOLD}{WHITE}{' '.join(title.split()) or session_id}{RST}", max(12, width - 23 - display_width(size)))
    head = truncate(f"{TEAL}Restored chat:{RST} {name} {size}", width - 7)
    print(f"\n  {DARK_SLATE}╭──{RST} {head} {DARK_SLATE}{'─' * (width - 6 - display_width(head))}╮{RST}\n")

    from axon.ui.input import _prompt_agent
    level = getattr(getattr(_prompt_agent(), "renderer", None), "trace_level", "normal")
    rows: list[str] = []
    if path:
        try:
            from axon.ui.history_view import format_session_history
            rows = format_session_history(Path(path), width=width - 2, tag="(restored)", trace_level=level)
        except Exception:
            rows = []
    if not rows:
        from axon.ui.render import TRACE_LEVELS, format_conversation_replay
        try:
            rows = format_conversation_replay(msgs, width=width - 2, detail=TRACE_LEVELS.index(level))
        except Exception:
            rows = [f"  {SLATE}(could not draw the restored conversation){RST}"]
    while rows and not strip_ansi(rows[-1]).strip():
        rows.pop()
    sys.stdout.write("\n".join(rows) + "\n\n")
    if hint := _typed_only("/transcript opens it with every tool output expandable"):
        print(f"  {SLATE}{hint}{RST}\n")

    if ledger is not None and render.USAGE_SUMMARY:
        reason_tok = int(getattr(ledger, "total_reasoning_tokens", 0) or 0)
        reason_info = f" · reasoning: {reason_tok:,}" if reason_tok > 0 else ""
        usage_txt = f"{WHITE}{BOLD}{tot_tok:,}{RST} {SLATE}tokens (in: {in_tok:,} · out: {out_tok:,}{reason_info}){RST}" if tot_tok else f"{SLATE}no usage recorded{RST}"
        print(f"  {DARK_SLATE}├── {TEAL}{BOLD}Session usage:{RST} {usage_txt} {DARK_SLATE}·{RST} {GOLD}{BOLD}Total Cost: ${cost_val:.5f}{RST}")
    print(f"  {DARK_SLATE}╰──{'─' * max(2, width - 4)}╯{RST}\n")


def _resume_preview(m: Any) -> list[str]:
    """What is in a chat, under the list: your first messages and how it ended."""
    from axon import platform as plat
    from axon.ui.theme import sanitize, term_width
    def row(text: str) -> str:
        return plat.truncate_ansi("    " + " ".join(sanitize(text).split()), term_width() - 2)
    prompts = getattr(m, "prompts", None) or [m.first_prompt]
    out = [""] + [f"{WHITE}{row('› ' + p)}{RST}" for p in prompts[:4]]
    end = getattr(m, "last_message", "") or getattr(m, "first_answer", "")
    return out + ([f"{SLATE}{row(end)}{RST}"] if end else [])


def pick_session(recent: list[Any], active_id: str = "", project: str = "", store: Any = None) -> str | None:
    """Searchable session picker (type to filter by title, id, tag or model). Non-TTY: numbered menu.
    With *store*: Ctrl+R renames, Ctrl+A lists the chats of all projects."""
    from axon import platform as plat
    if not plat.is_interactive():
        labels = {f"{m.session_id}  · {m.first_prompt[:40]}": m.session_id for m in recent}
        sel = pick(list(labels), title="Select Session to Resume")
        return labels.get(sel) if sel else None
    from axon.ui import render
    from axon.ui.picker import SelectItem, Selector
    here = {m.session_id for m in recent}
    everywhere = getattr(store, "list_everywhere", None)
    state = {"all": False, "preview": False}

    def items(metas: list[Any]) -> list[SelectItem]:
        out = []
        for m in metas:
            star = f"{GOLD}★{RST}" if getattr(m, "is_starred", False) else " "
            tags = " ".join(f"#{t}" for t in getattr(m, "tags", []) or [])
            hint = f"{_fmt_ts(m.created_at)} · {plural(m.message_count, 'msg')}{render.cost_note(getattr(m, 'total_cost', 0.0))}"
            if state["all"] and getattr(m, "workspace", ""):
                hint = f"{Path(m.workspace).name} · {hint}"
            out.append(SelectItem(label=truncate(" ".join((m.first_prompt or m.session_id).split()), 70), value=m, hint=hint, badge=star,
                                  search=f"{m.session_id} {tags} {m.model} {getattr(m, 'workspace', '')}"))
        return out

    def on_key(sel: Selector, key: str) -> bool:
        cur = sel.current()
        m = cur.value if cur is not None else None
        if key == "enter" and m is not None and m.session_id not in here:
            sel.flash(f"That chat is in {m.workspace or 'another folder'}. Start Axon there: axon --resume {m.session_id}", GOLD)
        elif key == " " and not sel.query:
            state["preview"] = not state["preview"]
        elif key == "ctrl-r" and m is not None and store is not None:
            title = sel.prompt_line(f"{GOLD}New name:{RST} ")
            if title:
                if m.session_id in here:
                    store.rename_session(title, m.session_id)
                else:
                    store.rename_session(title, m.session_id, path=m.path)
                m.first_prompt = cur.label = title
                sel.flash("✓ Renamed")
        elif key == "ctrl-a" and callable(everywhere):
            state["all"] = not state["all"]
            sel.set_items(items(everywhere() if state["all"] else recent), keep_index=False)
            sel.subtitle = "all projects" if state["all"] else "this project"
        else:
            return False
        return True

    keys = ["↑↓ move", "enter open", "space preview"] + (["ctrl+r rename"] if store is not None else []) \
        + (["ctrl+a all projects"] if callable(everywhere) else []) + ["esc cancel"]
    title = f"Resume session · {project}" if project else "Resume session"
    chosen = Selector(items(recent), title=title, subtitle=f"{len(recent)} saved · type to search",
                      filterable=True, placeholder="search title, id, #tag or model", max_visible=12, on_key=on_key,
                      footer=" · ".join(keys),
                      extra_lines=lambda s: _resume_preview(s.current().value) if state["preview"] and s.current() else [],
                      ).run()
    value = getattr(chosen, "value", None)
    return str(getattr(value, "session_id", value)) if value else None


def handle_resume(agent: Agent, session_id: str = "") -> None:
    store = agent.session
    recent = store.list_recent(limit=None)
    if not recent:
        print(f"\n  {SLATE}No past sessions found to resume.{RST}\n")
        return

    ids = [m.session_id for m in recent]
    arg = session_id.strip()
    chosen: str | None
    if arg:
        chosen, candidates = _match_session(ids, arg)
        if not chosen and not candidates:
            chosen, candidates = _match_title(recent, arg)      # a renamed session is known by its title, not its id
        if not chosen and candidates:
            titles = {m.session_id: m.first_prompt for m in recent}
            print(f"\n  {GOLD}'{arg}' matches {len(candidates)} sessions - be more specific, or use the id:{RST}")
            for c in candidates[:8]:
                print(f"    {SLATE}{c}{RST}  {WHITE}{str(titles.get(c) or '')[:48]}{RST}")
            if len(candidates) > 8:
                print(f"    {SLATE}… {len(candidates) - 8} more{RST}")
            print()
            return
        if not chosen:
            print(f"\n  {ROSE}✗ Session not found: {arg}{RST}\n")
            return
    else:
        try:
            chosen = pick_session(recent, store.active_session_id, project=_project_name(store), store=store)
        except TypeError:  # a patched picker with the old signature
            chosen = pick_session(recent, store.active_session_id)

    if not chosen:
        from axon import platform as plat
        if not plat.is_interactive():      # in a terminal the menu just closes, like every other one
            print(f"\n  {SLATE}(Session unchanged){RST}\n")
        return
    from axon.commands.workspace_cmds import stop_loops
    stop_loops(agent)                # scheduled prompts belong to the session that asked for them
    agent.conversation = store.load(chosen)
    agent.ledger = store.load_ledger(chosen, agent.settings.model)
    from axon.session.store import restore_retry_state
    restore_retry_state(agent, chosen)
    from axon.commands.workspace_cmds import restore_cron_jobs
    restore_cron_jobs(agent, chosen)
    cp = getattr(agent, "checkpoints", None)
    if cp is not None and hasattr(cp, "set_session"):
        try:
            cp.set_session(chosen)  # /rewind keeps working on the resumed session's file snapshots
        except Exception:
            pass
    try:
        from axon.agent.subagent import sync_subagents_for_session
        sync_subagents_for_session(agent)
    except Exception:
        pass
    try:
        from axon.session import activity
        activity.record("resume", {"session": chosen, "messages": len(agent.conversation.messages)}, agent=agent)
    except Exception:
        pass
    from axon.ui.history_view import session_file
    render_restored_conversation(agent.conversation, chosen, ledger=agent.ledger, path=session_file(agent, chosen),
                                 title=next((m.first_prompt for m in recent if m.session_id == chosen), ""))


def _assistant_text_and_tools(content: Any, tool_calls: Any = None) -> tuple[str, list[dict[str, Any]]]:
    """The readable text and tool calls of an assistant message, so a branched chat shows the same replies as the original."""
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    uses: list[dict[str, Any]] = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif b.get("type") == "tool_use":
            uses.append({"id": b.get("id"), "name": b.get("name"), "input": b.get("input") or {}})
    for tc in tool_calls or []:
        if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
            uses.append({"id": tc.get("id"), "name": tc["function"].get("name"), "input": {}})
    return "".join(texts), uses


def handle_branch(agent: Agent, name: str = "") -> None:
    """Fork the current conversation into a new session (the original is untouched)."""
    store = agent.session
    old_id = store.active_session_id
    clean = re.sub(r"[^A-Za-z0-9_-]+", "-", name.strip()).strip("-")[:40]
    if clean:
        # a name such as "sub_3" must not turn the id into "<id>_branch_sub_3", which reads as a subagent's id
        new_id = f"{old_id}_branch_{clean}".replace("_sub_", "_sub-")
    else:
        new_id = f"{old_id}_branch_{int(datetime.datetime.now().timestamp())}"
    n = 2
    base = new_id
    while store.exists(new_id):
        new_id = f"{base}-{n}"
        n += 1
    store.open(new_id)
    for m in agent.conversation.messages:
        role = m.get("role")
        content = m.get("content")
        if role == "user" and isinstance(content, list) and content and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            # Tool results go back as tool_results records, so the branch's prompts (rewind points,
            # retry, titles) are only the prompts the user typed.
            store.append("tool_results", [
                {"tool_use_id": b.get("tool_use_id"), "content": b.get("content", ""),
                 "is_error": bool(b.get("is_error")),
                 **({"images": b["images"]} if b.get("images") else {})} for b in content])
        elif role == "user":
            store.append("user_message", {"role": "user", "content": m.get("content", "")})
        elif role == "assistant":
            text, uses = _assistant_text_and_tools(content, m.get("tool_calls"))
            store.append("assistant_turn", {"native": dict(m), "text": text, "tool_uses": uses, "usage": None})
        elif role == "tool":
            store.append("tool_results", [dict(m)])
    if clean:
        store.rename_session(name.strip())
    print(f"\n  {TEAL}✓ Branched into {BOLD}{new_id}{RST}{TEAL} · original {old_id} preserved.{RST}\n")
