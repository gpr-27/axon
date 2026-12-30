"""
Monitor: wait until a background shell prints a line matching a regex, or exits, or a timeout passes; or, with
``watch``, return at once and send matching lines to the agent as notices while it works.
"""
from __future__ import annotations

import itertools
import re
import threading
import time
from typing import Any, ClassVar

from axon import interruptible
from axon.agent import shell_notices
from axon.errors import ToolError
from axon.tools.base import Tool, ToolContext, int_arg, output_cap
from axon.tools.shell import BACKGROUND, _clean_output, background_result, promise

MAX_WAIT_S = 600

WATCH_DEFAULT_S = 300
WATCH_MAX_S = 1800
WATCH_SETTLE_S = 1.0        # lines that come together go in one notice
WATCH_GAP_S = 10.0          # at least this long between two notices of one watch
WATCH_MAX_NOTICES = 12      # then the watch ends: a noisy log is for BashOutput
WATCH_LINES = 20            # lines shown in one notice; the rest are counted
MAX_WATCHES = 8
KEPT_WATCHES = 50           # ended ones /tasks still lists
KEPT_LINES = 200
_ids = itertools.count(1)


class Watch:
    """One background shell watched for one agent. Its own cursor: BashOutput is not disturbed."""

    def __init__(self, shell: Any, agent: Any, rx: re.Pattern[str] | None, seconds: int) -> None:
        self.shell, self.agent, self.rx, self.seconds = shell, agent, rx, seconds
        self.lead = shell_notices.lead_of(agent)
        self.session_id = shell_notices.session_id(self.lead)
        self.stopped = threading.Event()
        with shell.stream.lock:
            self.pos = max(shell.stream.read_at, shell.stream.base)      # what the agent has not read yet
        self.partial, self.lines, self.more, self.sent = "", [], 0, 0
        self.item: Any = None
        self.id, self.started, self.ended_at = f"watch_{next(_ids)}", time.time(), 0.0
        self.ended, self.stopped_by, self.output = "", "", []        # why it stopped, and every line it passed on
        self.thread = threading.Thread(target=self.run, daemon=True, name=f"watch-{shell.id}")

    def _read(self, last: bool) -> None:
        stream = self.shell.stream
        with stream.lock:
            start = max(self.pos, stream.base)
            text = stream.buf[start - stream.base:]
            self.pos = stream.base + len(stream.buf)
        parts = (self.partial + text).split("\n")
        self.partial = parts.pop()[-10_000:]
        if last and self.partial:
            parts, self.partial = [*parts, self.partial], ""
        for line in parts:
            line = _clean_output(line).rstrip()
            if line and (self.rx is None or self.rx.search(line)):
                if len(self.lines) < WATCH_LINES:
                    self.lines.append(line[:300])
                else:
                    self.more += 1

    def _send(self, note: str = "") -> None:
        count = len(self.lines) + self.more
        what = f"{count} new line{'s' if count != 1 else ''}" if count else "no more lines"
        text = f"[Background watch on {self.shell.id}: {what}{note}: {shell_notices.defused(shell_notices.one_line(self.shell.command, 80))}]"
        if self.lines:
            text += "\n" + shell_notices.fenced("\n".join(self.lines))
            if self.more:
                text += f"\n({self.more} more not shown; BashOutput(shell_id={self.shell.id!r}) has them)"
        self.output = (self.output + self.lines)[-KEPT_LINES:]
        if self.lead is not None and shell_notices.session_id(self.lead) == self.session_id:
            self.item = shell_notices.deliver(self.agent, self.lead, text, self.shell.id)
            self.sent += 1
        self.lines, self.more = [], 0

    def _unread(self) -> bool:
        return self.item is not None and any(it is self.item[1] for it in list(self.item[0].items))

    def stop(self, by: str = "") -> None:
        self.stopped_by = by
        self.ended = self.ended or (f"stopped by {by}" if by else "stopped")
        self.stopped.set()

    def run(self) -> None:
        try:
            self._follow()
        finally:
            self.ended_at = time.time()
            self.ended = self.ended or "stopped"

    def _follow(self) -> None:
        deadline = time.monotonic() + self.seconds
        first, last_sent = 0.0, -WATCH_GAP_S
        while not self.stopped.wait(0.1):
            ended = self.shell.proc.poll() is not None
            if ended:
                self.shell.reader.join(timeout=1.0)
            late = time.monotonic() >= deadline
            self._read(ended or late)
            now = time.monotonic()
            if self.lines and not first:
                first = now
            if ended or late:
                break
            # A notice nobody has read yet holds the next one back: the lines gather instead.
            if first and now - first >= WATCH_SETTLE_S and now - last_sent >= WATCH_GAP_S and not self._unread():
                if self.sent >= WATCH_MAX_NOTICES - 1:
                    self.ended = "stopped: it matched too much"
                    self._send("; the watch stops here, it matches too much")
                    return
                self._send()
                first, last_sent = 0.0, now
        if self.stopped.is_set():
            return
        self.ended = "the command still runs, the watch reached its time limit" if self.shell.proc.poll() is None else "the command ended"
        if self.shell.proc.poll() is None:
            self._send(f"; the watch ended at its {self.seconds}s deadline, the command still runs")
        elif self.lines:
            self._send("; the command has ended")


_watches: dict[tuple[int, str], Watch] = {}
history: list[Watch] = []        # oldest first, ended ones included
_watch_lock = threading.Lock()


def start_watch(shell: Any, agent: Any, rx: re.Pattern[str] | None, seconds: int) -> Watch:
    """Start (or replace) the watch of *agent* on *shell*."""
    with _watch_lock:
        for key, old in list(_watches.items()):
            if not old.thread.is_alive():
                del _watches[key]
        key = (id(agent), shell.id)
        if key in _watches:
            _watches[key].stop()
        elif len(_watches) >= MAX_WATCHES:
            raise ToolError(f"{MAX_WATCHES} watches already run; wait for one to end.")
        watch = _watches[key] = Watch(shell, agent, rx, seconds)
        history.append(watch)
        del history[:-KEPT_WATCHES]
    watch.thread.start()
    return watch


class MonitorTool(Tool):
    name: ClassVar[str] = "Monitor"
    description: ClassVar[str] = (
        "Wait for a background shell (Bash run_in_background) to print output matching `pattern` (regex) or to exit, "
        "up to timeout_s (default 60, max 600). Returns the new output and why it stopped. Use it instead of "
        "polling BashOutput in a loop (dev servers, builds, watchers). With watch=true it returns at once and matching new "
        "lines reach you as notices while you work (timeout_s is then the watch's deadline: default 300, max 1800)."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "shell_id": {"type": "string", "description": "Background shell id, e.g. bash_1"},
            "pattern": {"type": "string", "description": "Regex to wait for in new output; omit to wait for exit"},
            "timeout_s": {"type": "integer", "minimum": 1, "maximum": WATCH_MAX_S,
                          "description": "Max wait (default 60, max 600); with watch, the deadline (default 300, max 1800)"},
            "watch": {"type": "boolean", "description": "Do not wait: send new matching lines as notices"},
        },
        "required": ["shell_id"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = True
    default_permission: ClassVar[str] = "allow"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        shell = BACKGROUND.get(str(args.get("shell_id", "")).strip())
        watch = bool(args.get("watch"))
        timeout = int_arg(args, "timeout_s", WATCH_DEFAULT_S if watch else 60, lo=1,
                          hi=WATCH_MAX_S if watch else MAX_WAIT_S, strict=True)
        pat = args.get("pattern")
        rx = None
        if pat not in (None, ""):
            if not isinstance(pat, str):
                raise ToolError("Argument 'pattern' must be a string (a regex).")
            try:
                rx = re.compile(pat, re.M)
            except re.error as e:
                raise ToolError(f"Invalid pattern regex: {e}") from e

        if watch:
            if shell_notices.lead_of(getattr(ctx, "agent", None)) is None:
                raise ToolError("Nothing here can receive notices: call Monitor without watch.")
            if shell.proc.poll() is None:
                start_watch(shell, ctx.agent, rx, timeout)
                return (f"[{shell.id}] watching for {timeout}s. Matching new lines arrive as notices while you work. "
                        f"{promise(ctx)}")

        seen, skipped = "", 0
        deadline = time.monotonic() + timeout
        reason = ""
        while True:
            chunk, skip = shell.stream.read_new()
            skipped += skip
            if chunk:
                seen += chunk
            exited = shell.proc.poll() is not None
            if exited:  # let the reader thread drain what is left in the pipe
                shell.reader.join(timeout=2)
                chunk, skip = shell.stream.read_new()
                skipped += skip
                seen += chunk
            clean = _clean_output(seen)
            if rx is not None:
                m = rx.search(clean)
                if m:
                    reason = f"matched {pat!r}"
                    break
            if exited:
                reason = f"process {shell.status}"
                break
            if time.monotonic() >= deadline:
                reason = f"timed out after {timeout}s"
                break
            interruptible.sleep(0.1)
        if shell.proc.poll() is not None:
            shell_notices.seen(shell, getattr(ctx, "agent", None))
        cap = output_cap(ctx, 30_000)
        if len(clean) > cap:
            skipped += len(clean) - cap
            clean = clean[-cap:]
        note = f"\n[{skipped} earlier characters not shown]" if skipped else ""
        head = f"[{shell.id}] {reason} · {shell.status} · {time.time() - shell.started:.0f}s"
        result = f"{head}{note}\n{clean.strip(chr(10)) or '(no new output)'}"
        return background_result(shell, result) if reason.startswith("process ") else result   # a match is what was asked for

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return super().summarize(args, output, True)
        return output.split("\n", 1)[0][:90]
