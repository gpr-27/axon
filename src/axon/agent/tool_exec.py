"""Running tool calls: batches, permission checks and approvals, results. Part of ``Agent`` (agent/loop.py)."""
from __future__ import annotations

import contextlib
import threading
import time
from concurrent.futures import FIRST_COMPLETED, wait
from typing import Any, Callable
from axon import storage, untrusted
from axon.context import tool_output
from axon.errors import ToolError
from axon.agent import evidence, filechanges
from axon.tools import diagnostics
from axon.agent.trace import (
    MemoryLoadedEvent,
    PermissionDecisionEvent,
    ToolTiming,
)
from axon.tools.base import ToolContext
from axon.tools.registry import check_args
from axon.permissions.engine import Decision as _Decision
from axon.permissions.rules import PATH_ARG_KEYS
from axon.runtime.asking import asking
from axon.permissions import netproxy, sandbox
from axon.providers.base import (
    ToolBatchStart,
    ToolExecutionResult,
    ToolExecutionStart,
    ToolResultBlock,
    ToolUseBlock,
)
from axon.agent.turn_common import FILE_PATH_KEYS, FILE_TOOLS, PARALLEL_SAFE_TOOLS, SHELL_TOOLS, WRITE_TOOLS


_BASH_READ_RE = None


def _bash_read_target(command: str) -> str | None:
    """`cat x` / `head -n 5 x` / `Get-Content x` of a single file counts as a read."""
    import re
    global _BASH_READ_RE
    if _BASH_READ_RE is None:
        _BASH_READ_RE = re.compile(r"^\s*(?:cat|head|tail|less|more|type|Get-Content|gc)\s+(?:-{1,2}[\w=-]+\s+(?:\d+\s+)?)*(\"[^\"]+\"|'[^']+'|[^\s|;&<>]+)\s*$", re.IGNORECASE)
    m = _BASH_READ_RE.match(command or "")
    return m.group(1).strip("\"'") if m else None


@contextlib.contextmanager
def _pause_input() -> Any:
    """Pause the in-flight keystroke listener and live spinners so prompts can read stdin."""
    with contextlib.ExitStack() as stack:
        try:
            from axon.ui.in_flight import paused  # type: ignore[attr-defined]
            stack.enter_context(paused())
        except Exception:
            pass
        try:
            from axon.ui.render import pause_spinners  # type: ignore[attr-defined]
            stack.enter_context(pause_spinners())
        except Exception:
            pass
        yield


class ToolExecution:
    @staticmethod
    def _observations(tool_uses: list[ToolUseBlock], results: list[ToolResultBlock], iteration: int) -> list[dict[str, Any]]:
        """Structured metadata about tool results fed into the next model call (for the UI)."""
        out: list[dict[str, Any]] = []
        total = len(tool_uses)
        for idx, (tu, res) in enumerate(zip(tool_uses, results), 1):
            c_str = str(res.content) if res else ""
            lines = c_str.splitlines()
            target = (
                tu.input.get("path") or tu.input.get("command") or tu.input.get("pattern")
                or tu.input.get("query") or tu.input.get("url") or ""
            ) if isinstance(tu.input, dict) else ""
            out.append({
                "id": tu.id,
                "name": tu.name,
                "input": dict(tu.input) if isinstance(tu.input, dict) else {},
                "target": str(target)[:70],
                "lines": len(lines),
                "bytes": len(c_str.encode("utf-8", errors="replace")),
                "tokens": max(1, int(len(c_str) / 3.7)),
                "preview": (lines[0].strip() if lines else "(No output text returned)")[:90],
                "is_error": bool(res.is_error) if res else True,
                "source_round": iteration,
                "dest_call": iteration + 1,
                "obs_num": idx,
                "total_in_round": total,
            })
        return out

    # ── tool execution ──────────────────────────────────────────────
    def _parallel_safe(self, tu: ToolUseBlock) -> bool:
        if tu.name in PARALLEL_SAFE_TOOLS:
            return True
        if getattr(tu, "parse_error", None):
            return False   # answered with an error, never run: keep it out of the parallel pool
        try:
            from axon.tools.base import is_serial
            return not is_serial(self.registry.get(tu.name))   # a tool marked serial never runs beside another call
        except Exception:
            return True  # unknown tools resolve instantly to an error result

    def _execute_batch(self, tool_uses: list[ToolUseBlock]) -> list[ToolResultBlock]:
        """Execute tool uses. Every slot is pre-allocated so each tool_use gets a result (Law 1).
        Read-only tools (and Task) run concurrently, bounded by settings.parallel_tools."""
        from axon.agent import loop as _loop      # looked up there, so a patch of the loop module still applies
        has_tasks = any(tu.name == "Task" for tu in tool_uses)
        workers = max(1, min(int(self.settings.parallel_tools or 1), len(tool_uses)))
        parallel = all(self._parallel_safe(tu) for tu in tool_uses) and (
            (len(tool_uses) > 1 and workers > 1) or has_tasks
        )
        if tool_uses:
            self._emit(
                ToolBatchStart(
                    total_count=len(tool_uses),
                    tools=tool_uses,
                    user_prompt=self._current_turn_prompt,
                    mode=self.settings.mode,
                    parallel=parallel,
                )
            )

        results: list[ToolResultBlock | None] = [None] * len(tool_uses)
        self._partial_results = results
        self._batch_parallel = parallel
        self._batch_cancel = threading.Event()
        self._batch_threads = {}
        self._save_early = len(tool_uses) > 1

        if parallel:
            pool = _loop.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="axon-tool")
            # Number the batch's subagents in the order the model asked for them, before any thread starts,
            # so "Subagent 1" is always the first Task call (not whichever thread happened to run first).
            batch_nums: set[int] = set()
            for tu in tool_uses:
                if tu.name == "Task" and isinstance(tu.input, dict) and str(tu.input.get("prompt") or tu.input.get("subtask") or "").strip():
                    batch_nums.add(self.subagents.reserve(tu.id))  # same check TaskTool.run makes, so rejected calls leave no gap
            try:
                monitored = has_tasks and self._interactive_monitor()
                if monitored:                # from before the first thread starts: no "subagent started" line above the frame
                    self._held_events = []
                future_map = {pool.submit(self._run_one, tu): idx for idx, tu in enumerate(tool_uses)}
                if monitored:
                    try:
                        from axon.ui.subagent_monitor import run_live_subagent_monitor
                        with _pause_input():
                            run_live_subagent_monitor(future_map, self.subagents, agent=self)
                    except Exception as e:  # a monitor/UI bug must not cancel the batch
                        self.journal("error", {"error": f"live subagent monitor failed: {type(e).__name__}: {e}"})
                    finally:
                        held, self._held_events = self._held_events or [], None
                        self._deliver_after_monitor(held, tool_uses, batch_nums)
                pending = set(future_map)
                while pending:
                    done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                    for fut in done:
                        idx = future_map[fut]
                        try:
                            results[idx] = fut.result()
                        except Exception as e:
                            results[idx] = self._error_result(tool_uses[idx], f"Tool error: {type(e).__name__}: {e}")
            except BaseException:
                self._batch_cancel.set()
                pool.shutdown(wait=False, cancel_futures=True)
                self._cancel_server_calls()
                if has_tasks:
                    # Nobody waits for the batch any more: stop the subagents it waited for instead of letting them
                    # keep calling the model and editing files. The ones in the background were meant to go on.
                    try:
                        self.subagents.cancel_all(waited_only=True)
                    except Exception:
                        pass
                raise
            pool.shutdown(wait=True)
        else:
            failed = ""                      # steps of one plan (see Tool.steps): after one that failed the rest would act on the wrong page
            for idx, tu in enumerate(tool_uses):
                try:
                    step = getattr(self.registry.get(tu.name), "steps", False) is True
                except Exception:            # an unknown tool: its own answer says so, the other calls still run
                    step = False
                if step and failed:
                    results[idx] = self._error_result(tu, f"Not run, so nothing was done: {failed} before it in this turn failed. Look at that answer first.")
                    continue
                try:
                    results[idx] = self._run_one(tu)
                except Exception as e:
                    results[idx] = self._error_result(tu, f"Tool error: {type(e).__name__}: {e}")
                if step and results[idx].is_error:
                    failed = tu.name

        final: list[ToolResultBlock] = []
        for r, tu in zip(results, tool_uses):
            final.append(r if r is not None else self._error_result(tu, "Tool execution did not produce a result."))
        self._last_batch = list(zip(tool_uses, final))

        return final

    def _cancel_server_calls(self) -> None:
        """Esc during a parallel batch: tell the MCP servers whose calls still run to stop working on them."""
        for tid, name in list(self._batch_threads.items()):
            try:
                client = getattr(getattr(self.registry.get(name), "_connection", None), "client", None)
                if client is not None:
                    client.cancel_thread_call(tid, "interrupted by the user")
            except Exception:
                continue

    def _save_result_early(self, res: ToolResultBlock, name: str) -> None:
        """A call that may have changed something is finished while others of its batch still run: its result is saved at once,
        so after a crash the model knows it was done. The batch's own record replaces it."""
        if not self._save_early:
            return
        try:
            if getattr(self.registry.get(name), "readonly", False) is True:
                return
            save = getattr(self.session, "append_early_result", None)
            if callable(save):
                save(res)
        except Exception:
            pass

    def _deliver_after_monitor(self, held: list[Any], tool_uses: list[ToolUseBlock], batch_nums: set[int]) -> None:
        """Print a fan-out once the live monitor closes: each Task call's block, in the order the model asked for them.
        From the detailed trace level a table of this batch's subagents with all of their steps comes first."""
        tasks = [t for t in self.subagents.all_tasks() if t.index in batch_nums]
        if tasks and int(getattr(self.renderer, "level", 1)) >= 2:
            try:
                from axon.ui.render import render_subagent_dashboard
                render_subagent_dashboard(tasks, step_events=[ev for ev in held if type(ev).__name__ == "SubagentStep"])
            except Exception:
                pass
        order = {tu.id: i for i, tu in enumerate(tool_uses)}
        quiet = ("SubagentEvent", "SubagentStep")     # the blocks (or the table) cover these; a held retry is still shown
        rank = lambda ev: order.get(getattr(ev, "id", None) or getattr(ev, "tool_use_id", None), -1)  # noqa: E731
        for ev in sorted(held, key=rank):
            self._deliver(ev, show=type(ev).__name__ not in quiet, held=True)

    def _interactive_monitor(self) -> bool:
        if self.is_subagent or self.on_event is None:
            return False
        import sys
        from axon.ui import fullscreen
        if fullscreen.active() is not None:      # the calls' own blocks show the steps live, a click opens one
            return False
        try:
            return bool(sys.stdin.isatty() and sys.stdout.isatty())
        except Exception:
            return False

    def _error_result(self, block: ToolUseBlock, content: str) -> ToolResultBlock:
        res = ToolResultBlock(tool_use_id=block.id, content=content, is_error=True)
        self._emit(ToolExecutionResult(id=block.id, name=block.name, input=block.input, content=content, is_error=True))
        return res

    def _perm_event(self, block: ToolUseBlock, outcome: str, reason: str, source: str, approval: str | None = None,
                    rule: str = "") -> None:
        self._emit(PermissionDecisionEvent(id=block.id, tool=block.name, outcome=outcome, reason=reason, source=source,
                                           approval=approval, rule=str(rule or ""),
                                           mode=str(getattr(self.settings, "mode", "") or "")))
        try:
            self.session.append_permission(block.id, block.name, outcome, reason, source=source, approval=approval)
        except Exception:
            pass
        if source in ("user", "hook", "no-approver") or outcome == "deny":
            self.journal("permission", {"tool_use_id": block.id, "tool": block.name, "outcome": outcome, "reason": reason,
                                        "source": source, "approval": approval})
        if outcome == "deny" and source != "hook":
            self._hook("PermissionDenied", {"tool_name": block.name, "tool_input": block.input if isinstance(block.input, dict) else {},
                                            "reason": reason, "source": source}, tool_use_id=block.id)

    def _note_full_output(self, block: ToolUseBlock, text: str) -> None:
        """Remember a complete-output file a tool saved itself (Bash), so the transcript references it."""
        m = self._FULL_OUTPUT_RE.search(text) if "(full output, " in text else None
        if m:
            if not isinstance(getattr(self, "_full_outputs", None), dict):
                self._full_outputs = {}
            self._full_outputs[block.id] = m.group(1)

    def _cap_output(self, text: str, block: ToolUseBlock | None = None) -> str:
        """Shorten a tool output for the model. The complete output is never dropped: it is saved to
        ``sessions/<session>/outputs/<number>-<tool>-<what>.txt`` and referenced from the result."""
        cap = tool_output.limit_for(self.settings, block.name if block is not None else "")
        saved_by_tool = (getattr(self, "_full_outputs", None) or {}).get(block.id, "") if block is not None else ""
        if saved_by_tool and tool_output.size(text) <= cap + 4096:
            return text  # the tool already cut it to the cap (its markers/notes add a little) and saved it in full
        if cap > 0 and tool_output.size(text) > cap:
            where = saved_by_tool
            try:
                if where:
                    raise StopIteration  # the tool already saved its complete output (e.g. Bash)
                from axon import storage
                name = "output"
                if block is not None:
                    given = block.input if isinstance(block.input, dict) else {}
                    what = next((given[k] for k in ("command", "path", "file_path", "pattern", "url", "query", "description")
                                 if isinstance(given.get(k), str) and given[k]), "")
                    name = f"{block.name} {what}"
                saved = storage.save_full_output(self.settings.workspace,
                                                 str(getattr(self.session, "active_session_id", "") or ""), name, text)
                if saved is not None:
                    where = str(saved)
                    if block is not None:
                        if not isinstance(getattr(self, "_full_outputs", None), dict):
                            self._full_outputs = {}
                        self._full_outputs[block.id] = where
            except StopIteration:
                pass
            except Exception:
                where = ""
            return tool_output.shorten(text, cap, where)
        return text

    def _grant_session(self, tool_name: str, tool_input: dict[str, Any] | None = None) -> None:
        """'Don't ask again this session': allow calls like this one until the session ends. How wide that is, the
        permission engine decides from the arguments; an engine without that knowledge allows every call of the tool."""
        narrow = getattr(self.permissions, "grant_session", None)
        if callable(narrow):
            try:
                narrow(tool_name, tool_input or {})
            except Exception as e:              # never widened instead: the next call simply asks again
                self.journal("error", {"error": f"session grant for {tool_name} failed: {type(e).__name__}: {e}"[:500]})
            return
        try:
            add = getattr(self.permissions, "add_session_rule", None)
            if callable(add):
                add("allow", tool_name)
                return
        except Exception:
            pass
        self._grant_always(tool_name, {})

    def _grant_always(self, tool_name: str, args: dict[str, Any]) -> None:
        try:
            grant_for = getattr(self.permissions, "grant_for", None)
            if callable(grant_for):
                grant_for(tool_name, args, self.settings.workspace)
                return
            from axon.permissions.rules import Rule
            self.permissions.grant_persistent(Rule(tool=tool_name, pattern="*"), self.settings.workspace)
        except Exception:
            pass

    def _after_file_access(self, tool_name: str, args: dict[str, Any], content: str) -> str:
        """On-demand memory (nested AXON.md, path-scoped rules) and MEMORY.md size checks."""
        target: str | None = None
        if tool_name in FILE_TOOLS:
            for k in FILE_PATH_KEYS:
                if args.get(k):
                    target = str(args[k])
                    break
        elif tool_name == "Bash":
            target = _bash_read_target(str(args.get("command", "")))
        if not target:
            return content
        from pathlib import Path as _P
        p = _P(target).expanduser()
        if not p.is_absolute():
            p = self.settings.workspace / p
        notes: list[str] = []
        try:  # skills in a sub-directory's .claude/skills load the first time a file there is touched
            if self.skills is not None and hasattr(self.skills, "load_nested_for"):
                self.skills.load_nested_for(p)
        except Exception:
            pass
        try:
            with self._memory_lock:
                loaded = self.memory.on_file_access(p)
                rendered = self.memory.render(loaded) if loaded else ""
            for node in loaded:
                self._emit(MemoryLoadedEvent(path=str(node.path), reason=node.reason, trigger=node.trigger or str(p), tokens=node.tokens))
                self._hook("InstructionsLoaded", {"file_path": str(node.path), "load_reason": "on_demand",
                                                  "trigger_file_path": str(p)})
            if rendered:
                notes.append(f"<system-reminder>\nAdditional instructions now apply (loaded because this file was accessed):\n\n{rendered}\n</system-reminder>")
        except Exception:
            pass
        if tool_name in WRITE_TOOLS and p.suffix == ".md" and p.name != "MEMORY.md" and not content.startswith("Error"):
            try:
                from axon.agent.memory import auto_memory_dir
                from axon.features import memory_files, memory_page
                if memory_files.scope_of_path(self.settings.workspace, p) is not None:
                    memory_page.refresh(self.settings.workspace)
                if p.resolve().parent == auto_memory_dir(self.settings.workspace).resolve():
                    self._emit(MemoryLoadedEvent(path=str(p), reason="saved", message=p.stem.replace("-", " ")))
            except Exception:
                pass
        if tool_name in WRITE_TOOLS and p.name == "MEMORY.md":
            try:
                from axon.agent.memory import auto_memory_dir, check_memory_index
                if p.resolve() == (auto_memory_dir(self.settings.workspace) / "MEMORY.md").resolve():
                    msg = check_memory_index(p)
                    if msg:
                        notes.append(msg)
            except Exception:
                pass
        return content + ("\n\n" + "\n\n".join(notes) if notes else "")

    def _run_one(self, block: ToolUseBlock) -> ToolResultBlock:
        """Pipeline: PreToolUse hook -> permission check -> execution -> PostToolUse hook (Law 4)."""
        t0 = time.time()
        me = threading.get_ident()
        self._batch_threads[me] = block.name
        try:
            with storage.for_session(self.settings.workspace, str(getattr(self.session, "active_session_id", "") or "")):
                res = self._run_one_inner(block)
        finally:
            self._batch_threads.pop(me, None)
        t1 = time.time()
        took = max(0.0, t1 - t0 - self._answer_waits.pop(block.id, 0.0))       # the time you took to answer is not run time
        self._save_result_early(res, block.name)
        self._tool_timings[block.id] = took
        text = untrusted.unwrap(str(res.content))
        try:
            from axon.session.activity import summarize_input
            inp = block.input if isinstance(block.input, dict) else {}
            target = (inp.get("path") or inp.get("file_path") or inp.get("command") or inp.get("pattern")
                      or inp.get("query") or inp.get("url") or inp.get("description") or "")
            full = (getattr(self, "_full_outputs", None) or {}).get(block.id, "")
            self.journal("tool", {"id": block.id, "name": block.name, "target": str(target)[:300],
                                  "input": summarize_input(inp), "is_error": bool(res.is_error),
                                  "duration_s": round(took, 3), "output_chars": len(text),
                                  "output_preview": text[:300], **({"full_output": full} if full else {})})
            if block.name in WRITE_TOOLS and not res.is_error and target:
                from axon.session.library import record_saved
                record_saved(str(target), action="written", source=f"model:{block.name}", agent=self)
        except Exception:
            pass
        self._emit(ToolTiming(
            id=block.id,
            name=block.name,
            started_at=t0,
            ended_at=t1,
            duration_s=took,
            lines=len(text.splitlines()),
            bytes=len(text.encode("utf-8", errors="replace")),
            est_tokens=max(1, int(len(text) / 3.7)) if text else 0,
            is_error=bool(res.is_error),
            parallel=self._batch_parallel,
        ))
        return res

    def _tool_start_event(self, block: ToolUseBlock) -> ToolExecutionStart:
        kwargs = dict(id=block.id, name=block.name, input=block.input, mode=self.settings.mode,
                      user_prompt=self._current_turn_prompt)
        why = self._rationales.get(block.id)
        if why:
            kwargs.update(rationale=why[0], rationale_source=why[1])
        parse_error = getattr(block, "parse_error", None)
        if parse_error:
            kwargs.update(parse_error=str(parse_error))
        server = self._mcp_server_of(block.name)
        if server:
            kwargs.update(server=server)
        return ToolExecutionStart(**kwargs)

    def _mcp_server_of(self, tool_name: str) -> str:
        """The MCP server a tool belongs to, or "" (also for a tool loaded through ToolSearch)."""
        try:
            tool = self.registry.get(tool_name)
        except Exception:
            return ""
        tool = getattr(tool, "target", tool)
        return str(getattr(tool, "server_name", "") or "")

    def _run_one_inner(self, block: ToolUseBlock) -> ToolResultBlock:
        self._emit(self._tool_start_event(block))

        parse_error = getattr(block, "parse_error", None)
        if parse_error:
            from axon.providers.toolflow import invalid_json_content
            raw = str((block.input or {}).get("raw") or "") if isinstance(block.input, dict) else ""
            hint = ("Re-issue the call with a valid JSON object of arguments"
                    + ("; for a large file, write it in smaller parts." if "max_tokens" in str(parse_error) else "."))
            return self._error_result(block, invalid_json_content(raw, f"{parse_error}. {hint}"))

        try:
            tool = self.registry.get(block.name)
        except ToolError as e:
            return self._error_result(block, str(e))

        tool_input: dict[str, Any] = dict(block.input) if isinstance(block.input, dict) else {}
        for key in PATH_ARG_KEYS:                          # the prompt names the scratch folder, a file tool needs its path
            if "AXON_SCRATCH_DIR" in str(tool_input.get(key)):
                tool_input[key] = self.permissions.with_scratch(str(tool_input[key]), str(tool_input[key]))
        hook_perm: str | None = None
        pre_context = ""
        pre = self._hook("PreToolUse", {"tool_name": tool.name, "tool_input": tool_input}, tool_use_id=block.id)
        if pre is not None:
            if pre.updated_input is not None:
                tool_input = dict(pre.updated_input)       # updatedInput replaces the whole input
            if pre.blocked or pre.permission_decision == "deny" or getattr(pre, "stop", False):
                reason = pre.message or getattr(pre, "stop_reason", "") or "no reason given"
                if getattr(pre, "stop", False):
                    self._hook_stop = self._hook_stop or str(getattr(pre, "stop_reason", "") or reason)
                self._perm_event(block, "deny", f"PreToolUse hook: {reason}", "hook")
                return self._error_result(block, f"Blocked by PreToolUse hook: {reason}")
            # "defer" only means something to a calling process in -p mode; elsewhere it is ignored.
            hook_perm = pre.permission_decision if pre.permission_decision in ("allow", "ask") else None
            pre_context = pre.additional_context

        untrusted.restore(self)
        decision = self.permissions.check(tool, tool_input, self.settings.mode)
        outcome = decision.outcome
        reason = str(decision.reason)
        if getattr(decision, "rule", None):
            source = "rule"
        elif "invariant" in reason.lower():
            source = "invariant"
        else:
            source = "mode"
        hard_ask = bool(getattr(decision, "hard", False))   # an ask rule, critical path or network read: no hook skips it
        delegates = tool.name == "Task" or (tool.name == "SendMessage" and not self.is_subagent)
        if delegates and self.settings.mode == "auto" and outcome != "deny" and not hard_ask:
            outcome, source, reason = "ask", "mode", "Delegated work is checked before a worker starts."
        elif tool.name == "Task" and outcome != "deny" and not hard_ask:
            # Delegation itself is safe; each subagent tool call is permission-checked on its own.
            outcome, source, reason = "allow", "delegation", "Delegation is allowed; subagent tool calls are checked individually."
        elif tool.name == "Task" and outcome == "deny" and not getattr(decision, "rule", None) and self.settings.mode == "plan":
            outcome, source, reason = "allow", "delegation", "Plan mode: subagents receive read-only tools only."
        if outcome == "deny":
            self._perm_event(block, "deny", reason, source, rule=getattr(decision, "rule", None) or "")
            return self._error_result(block, f"Permission Denied: {decision.reason}")
        if hook_perm == "allow" and outcome == "ask" and not hard_ask:
            outcome, source, reason = "allow", "hook", "Allowed by PreToolUse hook."
        elif hook_perm == "ask" and outcome == "allow":
            outcome, source = "ask", "hook"
            reason = str(getattr(pre, "permission_reason", "") or "") or "PreToolUse hook requested confirmation."
            decision = _Decision("ask", reason)     # the prompt states why it is asking, not the rule that allowed
        if outcome == "ask" and self.settings.mode == "auto" and not hard_ask and hook_perm != "ask":
            from axon.permissions import auto_mode        # a small classifier model decides what no rule decided
            from axon.agent.trace import AutoPermissionEvent
            auto = auto_mode.decide(self, tool, tool_input)
            self._emit(AutoPermissionEvent(id=block.id, tool=tool.name, outcome=auto.outcome, reason=auto.reason, source=auto.source,
                                           model=auto.model, usage=auto.usage, cost=auto.cost, duration_s=auto.duration_s))
            too_many = auto_mode.count_denial(self, auto.outcome)
            if auto.outcome == "allow":
                outcome, source, reason = "allow", "auto", auto.reason
            elif auto.outcome == "deny" and too_many:
                if self.on_approval is None:
                    self._auto_blocked = too_many
                reason = f"auto: asking — {too_many}; the last reason: {auto.reason}"
                decision = _Decision("ask", reason)
            elif auto.outcome == "deny":
                self._perm_event(block, "deny", auto.reason, "auto")
                return self._error_result(block, f"Permission Denied: auto mode blocked this call ({auto.reason}). "
                                                 "Do not retry it unchanged; choose another approach or ask the user.")
            else:
                reason = f"auto: asking — {auto.reason}"
                decision = _Decision("ask", reason)

        if outcome != "allow":
            req = self._hook("PermissionRequest", {"tool_name": tool.name, "tool_input": tool_input, "reason": reason},
                             tool_use_id=block.id)
            req_dec = getattr(req, "permission_decision", None) if req is not None else None
            if req is not None and getattr(req, "updated_input", None) is not None \
                    and dict(req.updated_input) != tool_input:
                # The hook rewrote the call: the rules are checked again on what will actually run.
                tool_input = dict(req.updated_input)
                decision = self.permissions.check(tool, tool_input, self.settings.mode)
                if decision.outcome == "deny":
                    self._perm_event(block, "deny", f"{decision.reason} (input rewritten by a PermissionRequest hook)",
                                     "rule" if getattr(decision, "rule", None) else "mode",
                                     rule=getattr(decision, "rule", None) or "")
                    return self._error_result(block, f"Permission Denied: {decision.reason}")
                if decision.outcome == "ask" and getattr(decision, "hard", False):
                    hard_ask = True
                    reason = str(decision.reason)
                    source = "rule" if getattr(decision, "rule", None) else source
            if req_dec == "allow" and hard_ask:
                pass        # an ask rule, critical path or network read: no hook answers for the user
            elif req_dec == "allow":
                outcome, source, reason = "allow", "hook", "Allowed by PermissionRequest hook."
                self._apply_permission_updates(getattr(req, "updated_permissions", None) or [])
            elif req_dec == "deny":
                why = str(getattr(req, "message", "") or "denied")
                if getattr(req, "interrupt", False):
                    self._hook_stop = self._hook_stop or f"PermissionRequest hook denied {tool.name} and stopped: {why}"
                self._perm_event(block, "deny", f"PermissionRequest hook: {why}", "hook")
                return self._error_result(block, f"Permission denied by PermissionRequest hook: {why}")
        if outcome == "ask" and tool.name == "ExitPlanMode" and self.settings.mode == "plan" \
                and (self.is_subagent or self.on_approval is None):
            outcome, reason = "allow", "Nobody can approve a plan here: it is reported and plan mode stays on."
        comment, approved = "", False
        if self._declined:
            self._perm_event(block, "deny", "The user declined an earlier action in this step.", "user")
            return self._error_result(block, "Not run: the user declined an earlier action in this step and the turn stopped.")
        if outcome == "allow":
            self._perm_event(block, "allow", reason, source, rule=getattr(decision, "rule", None) or "")
        else:
            if self.on_approval is None:
                self._perm_event(block, "deny", "Approval required but no interactive approver is available.", "no-approver")
                return self._error_result(
                    block,
                    f"Permission required for '{tool.name}' but no interactive approver is available. "
                    "Add an allow rule, or run with --mode acceptEdits / bypass.",
                )
            self.notify(f"Axon needs your permission to use {tool.name}", "permission_prompt")
            asked = time.time()
            # a rule made meanwhile may cover this call too: whoever holds the question open can ask that here
            with self._approval_lock, _pause_input(), asking(
                    lambda: hook_perm != "ask" and self.permissions.check(tool, tool_input, self.settings.mode).outcome == "allow"), \
                    self.run_state.waiting():
                approval = self.on_approval(tool.name, tool_input, decision)
            self._answer_waits[block.id] = time.time() - asked
            if approval not in ("once", "always", "rule"):
                approval = approval if approval == "deny" else "deny"          # anything that is not a clear yes is a no
            self._perm_event(block, "deny" if approval == "deny" else "allow", reason, "user", approval=str(approval),
                             rule=getattr(decision, "rule", None) or "")
            comment = str(getattr(approval, "comment", "") or "")
            if approval == "deny":
                # A reason lets the model carry on. A plain No stops the turn, in the main conversation only.
                self._declined = not comment and self.decline_ends_turn and not self.is_subagent
                return self._error_result(block, f"User declined this action. Their reason: {comment}" if comment else "User declined this action.")
            approved = True
            if tool.name == "ExitPlanMode":
                pass                     # a yes is for this plan only
            elif approval == "always":
                self._grant_session(tool.name, tool_input)
            elif approval == "rule":
                self._grant_always(tool.name, tool_input)

        ctx = ToolContext(
            workspace=self.settings.workspace,
            file_state=self.file_state,
            todos=self.todos,
            settings=self.settings,
            ledger=self.ledger,
            agent=self,
            checkpoints=self.checkpoints,
            tool_use_id=block.id,
            approved=approved,
            cancelled=self._batch_cancel,
            on_output=self._output_sink(block.id),
        )
        if self._batch_cancel.is_set():
            return self._error_result(block, "Not run: the user stopped the turn.")
        if tool.name == "Bash" and sandbox.enabled(self.settings):
            netproxy.register_asker(self, _pause_input)          # a new host is put to the person
        snapshot = self._snapshot_files(tool.name, tool_input)
        t_tool = time.monotonic()
        try:
            out = tool.run(check_args(tool, tool_input, block.name), ctx)
            self._note_full_output(block, str(out))
            content, is_error = self._cap_output(str(out), block), False
        except ToolError as e:
            self._note_full_output(block, str(e))    # a failed command may have saved its complete output too
            content, is_error = self._cap_output(str(e), block), True
        except Exception as e:
            content, is_error = f"Unexpected {type(e).__name__}: {e}", True
        changes = self._file_changes(snapshot)
        if changes:
            content = f"{content}\n{filechanges.summary_line(changes)}"
        outside = (getattr(tool, "target", tool).name, tool_input, self._mcp_server_of(block.name))
        content = untrusted.mark(self, outside[0], outside[1], content, outside[2])     # outside text is marked (SEC-17)

        if not is_error:
            content = self._after_file_access(tool.name, tool_input, content)
            content = diagnostics.after_edit(tool.name, tool_input, content, ctx)

        duration_ms = int((time.monotonic() - t_tool) * 1000)
        evidence.record(self, tool.name, tool_input, content, is_error, changes)
        post = self._hook(
            "PostToolUse",
            {"tool_name": tool.name, "tool_input": tool_input, "duration_ms": duration_ms,
             "tool_response": {"content": untrusted.unwrap(content)[:100_000], "is_error": is_error}},
            tool_use_id=block.id,
        )
        if post is not None:
            if getattr(post, "stop", False):
                self._hook_stop = self._hook_stop or str(getattr(post, "stop_reason", "") or "Stopped by PostToolUse hook")
            if getattr(post, "updated_tool_output", None) is not None:
                content = untrusted.mark(self, outside[0], outside[1], self._hook_tool_output(post.updated_tool_output), outside[2])
            extra = []
            if post.blocked and post.message:
                extra.append(f"[PostToolUse hook feedback]\n{post.message}")
            if post.additional_context:
                extra.append(f"[PostToolUse hook context]\n{post.additional_context}")
            if extra:
                content = content + "\n\n" + "\n\n".join(extra)
        if comment:
            content = f"{content}\n\n[The user approved this action with a comment]\n{comment}"
        if pre_context:
            content = f"{content}\n\n[PreToolUse hook context]\n{pre_context}"

        if is_error:
            fail = self._hook("PostToolUseFailure", {"tool_name": tool.name, "tool_input": tool_input,
                                                     "error": untrusted.unwrap(content)[:20_000], "is_interrupt": False,
                                                     "duration_ms": duration_ms}, tool_use_id=block.id)
            if fail is not None and getattr(fail, "stop", False):
                self._hook_stop = self._hook_stop or str(getattr(fail, "stop_reason", "") or "Stopped by PostToolUseFailure hook")
            if fail is not None and fail.blocked and fail.message:
                content = f"{content}\n\n[PostToolUseFailure hook feedback]\n{fail.message}"
            if fail is not None and getattr(fail, "additional_context", ""):
                content = f"{content}\n\n[PostToolUseFailure hook context]\n{fail.additional_context}"
        res = ToolResultBlock(tool_use_id=block.id, content=content, is_error=is_error,
                              images=() if is_error else tuple(ctx.images))
        self._emit(ToolExecutionResult(id=block.id, name=block.name, input=tool_input, content=untrusted.unwrap(res.content),
                                       is_error=res.is_error, changes=tuple(changes),
                                       server=self._mcp_server_of(block.name), duration_ms=duration_ms))
        return res

    def _output_sink(self, call_id: str) -> Callable[[str], None] | None:
        """Where a running tool hands over its output so far (``on_tool_output``), or None when nobody watches."""
        show = self.on_tool_output
        if show is None:
            return None

        def sink(text: str) -> None:
            try:
                show(call_id, text)
            except Exception:           # a screen that fails must not fail the command
                pass
        return sink

    def _snapshot_files(self, tool_name: str, tool_input: dict[str, Any]) -> filechanges.Snapshot | None:
        """Before a foreground shell command: the workspace's files, so the files it changes can be shown."""
        if tool_name not in SHELL_TOOLS or tool_input.get("run_in_background"):
            return None
        try:
            return filechanges.take_snapshot(self.settings.workspace)
        except Exception:
            return None

    def _file_changes(self, snapshot: filechanges.Snapshot | None) -> list[filechanges.FileChange]:
        if snapshot is None:
            return []
        try:
            return filechanges.changes_since(snapshot)
        except Exception:
            return []
