"""
What the lead is told about background commands: that one ended, what a watch saw, and, after a compaction, which still
run. A notice goes through the lead's message queue with ``origin="system"`` and wakes an idle lead the way a
subagent's report does (``subagent._wake_lead``). Its text is Axon's, never the person's, and the command's output in
it is marked as untrusted.
"""
from __future__ import annotations

import contextlib
import re
import time
from typing import Any

from axon.context.messages import SYSTEM_END, SYSTEM_NOTE

TAIL_LINES = 20
TAIL_CHARS = 2000
MAX_AUTO_WAKES = 10      # turns notices alone may start since the person last spoke; later ones wait for the next turn


def lead_of(agent: Any) -> Any:
    """The main conversation's agent, when *agent* can be told anything at all."""
    if agent is None:
        return None
    from axon.agent.subagent import _main_agent
    main = _main_agent(agent)
    return main if getattr(main, "message_queue", None) is not None else None


def session_id(agent: Any) -> str:
    return str(getattr(getattr(agent, "session", None), "active_session_id", "") or "")


def one_line(text: str, limit: int = 120) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def age(seconds: float) -> str:
    s = int(max(0.0, seconds))
    return f"{s}s" if s < 60 else (f"{s // 60}m {s % 60}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60}m")


def defused(text: str) -> str:
    """Text that cannot close the output tags or end (or open) Axon's own notice."""
    text = re.sub(r"(?i)<\s*/\s*(command-output)", r"<\\/\1", text)
    for mark in (SYSTEM_END, SYSTEM_NOTE[:32]):
        text = text.replace(mark, "(" + mark[1:])
    return text


def fenced(text: str) -> str:
    """A command's output inside tags it cannot close, marked as untrusted."""
    from axon import platform as plat
    return f"<command-output>\n{defused(plat.strip_ansi(text))}\n</command-output>"


def tail(text: str) -> str:
    lines = text.rstrip("\n").split("\n")
    out = "\n".join(lines[-TAIL_LINES:])
    return out[-TAIL_CHARS:]


def target_of(starter: Any, lead: Any) -> Any:
    """Who is told about a command: the subagent that started it while it still runs, else the lead."""
    task = getattr(starter, "subagent_task", None)
    live = task is not None and task.status == "running" and not task.closing and not task.stopped
    return starter if starter is not lead and live else lead


def deliver(starter: Any, lead: Any, text: str, sender: str, quiet: bool = False) -> tuple[Any, Any]:
    """Queue a notice for whoever is to be told. Returns (their queue, the item)."""
    # the lock a subagent's last look at its queue takes: a notice is read by it or goes to the lead
    with getattr(getattr(lead, "subagents", None), "_lock", None) or contextlib.nullcontext():
        target = target_of(starter, lead)
        item = push(target, text, sender, quiet)
    return target.message_queue, item


def push(target: Any, text: str, sender: str, quiet: bool = False) -> Any:
    """Queue a notice for *target* and, when it is an idle lead, wake it. *quiet*: read with its next turn."""
    quiet = quiet or getattr(target, "_auto_turns", 0) >= MAX_AUTO_WAKES
    item = target.message_queue.push(text, steer=True, origin="system", sender=sender, quiet=quiet)
    if not quiet and getattr(target, "parent_agent", None) is None:
        from axon.agent.subagent import _wake_lead
        _wake_lead(target)
    return item


def name_of(shell: Any, limit: int = 80) -> str:
    """'"Build the project" (bash_1)': what the model called it, or the command itself, and its id."""
    return f'"{defused(one_line(shell.title or shell.command, limit))}" ({shell.id})'


def how_it_ended(shell: Any) -> str:
    code = shell.proc.returncode
    if shell.stopped_by:
        return f"was stopped by {shell.stopped_by}"
    if code is not None and code < 0:
        try:
            import signal
            return f"was killed by {signal.Signals(-code).name}"
        except (ValueError, AttributeError):
            pass
    return f"failed with exit code {code}" if code else "finished"


def end_text(shell: Any) -> str:
    """The first line is a sentence: the person reads it too (tool_cards.notice_rows)."""
    took = age((shell.ended_at or time.time()) - shell.started)
    head = f"[Background command {name_of(shell)} {how_it_ended(shell)} after {took}]\nExit code: {shell.proc.returncode}"
    if shell.title:
        head += f"\nCommand: {defused(one_line(shell.command))}"
    if shell.logged:
        where = f"Full output: {shell.log_path}"
    elif shell.log_path and shell.log_cut:
        where = f"Output (cut at the size limit): {shell.log_path}"
    else:
        where = f"The output was not saved to a file; BashOutput(shell_id={shell.id!r}) returns it."
    with shell.stream.lock:
        last = tail(shell.stream.buf)
    return f"{head}\n{where}\n" + (f"Last lines:\n{fenced(last)}" if last.strip() else "It printed nothing.")


def command_ended(shell: Any) -> None:
    """Called once, from the shell's own thread. Says nothing when the lead already saw the end, or left that session."""
    if shell.lead is not None:
        from axon.session import guide
        guide.note(shell.lead)            # without a terminal nothing else looks until the next turn
    with shell.notice_lock:
        if shell.told:
            return
        shell.told = True
        lead = shell.lead
        if lead is None or session_id(lead) != shell.session_id:
            return
        shell.notice = deliver(shell.starter, lead, end_text(shell), shell.id, quiet=shell.stopped_by == "the user")


def seen(shell: Any, agent: Any = None) -> None:
    """A tool result showed *agent* that the command ended (or it stops the command itself): no notice is due, and
    one that still waits is taken back. Only the one who is to be told counts."""
    if agent is not None and agent is not target_of(shell.starter, shell.lead):
        return
    with shell.notice_lock:
        shell.told = True
        sent, shell.notice = shell.notice, None
        if sent is not None:
            sent[0].retract(sent[1].id)


def running_note(agent: Any) -> str:
    """After a compaction: which background commands still run ('' for none)."""
    from axon.tools.shell import BACKGROUND
    lead = lead_of(agent)
    if lead is None:
        return ""
    sid = session_id(lead)
    live = [s for s in BACKGROUND.all() if s.lead is lead and s.session_id == sid and s.proc.poll() is None
            and (agent is lead or s.starter is agent)]
    if not live:
        return ""
    rows = "\n".join(f"- {s.id}: {one_line(s.command)} · running for {age(time.time() - s.started)}" for s in live)
    return ("## Background commands that were running when the conversation was compacted\n\nThey were started earlier and "
            "keep running: do not start them again. You are told when one ends. BashOutput reads new output, KillShell stops "
            f"one.\n\n{rows}")
