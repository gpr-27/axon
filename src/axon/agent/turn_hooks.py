"""Hooks around a turn and the callbacks they use. Part of ``Agent`` (agent/loop.py)."""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any
from axon import interruptible
from axon.errors import ToolError
from axon.agent.state import record_usage
from axon.agent.trace import (
    HookEvent,
)
from axon.tools.base import ToolContext
from axon.agent.model_call import _provider_lock
from axon.agent.turn_common import _as_float


def classify_stop_failure(text: str) -> str:
    """Map an API error message to the StopFailure ``error`` type Claude Code reports."""
    t = (text or "").lower()
    table = (
        ("rate_limit", ("rate limit", "rate_limit", "429", "too many requests")),
        ("overloaded", ("overloaded", "529")),
        ("authentication_failed", ("authentication", "invalid api key", "unauthorized", "401", "invalid x-api-key")),
        ("billing_error", ("billing", "credit balance", "insufficient", "payment required", "402", "quota")),
        ("model_not_found", ("model not found", "model_not_found", "does not exist", "unknown model")),
        ("max_output_tokens", ("max_tokens", "max output", "maximum output")),
        ("invalid_request", ("invalid_request", "invalid request", "400", "bad request")),
        ("server_error", ("500", "502", "503", "504", "server error", "internal error", "bad gateway", "unavailable")),
    )
    for name, needles in table:
        if any(n in t for n in needles):
            return name
    return "unknown"


def _stop_hook_cap() -> int:
    """Consecutive continuations Stop hooks may force before the turn ends (CLAUDE_CODE_STOP_HOOK_BLOCK_CAP)."""
    try:
        return max(1, int(os.environ.get("CLAUDE_CODE_STOP_HOOK_BLOCK_CAP") or os.environ.get("AXON_STOP_HOOK_BLOCK_CAP") or 8))
    except ValueError:
        return 8


class TurnHooks:
    # ── hook plumbing ───────────────────────────────────────────────
    def _install_hook_callbacks(self) -> None:
        """Give the hook manager what prompt/agent/mcp_tool hooks need from the running agent."""
        h = self.hooks
        if self.is_subagent or h is None or not hasattr(h, "llm"):
            return          # a subagent shares its parent's hooks: they keep calling the parent
        h.llm = self._hook_llm
        h.mcp_call = self._hook_mcp_call
        h.on_async = self._on_async_hook

    def _hook_llm(self, prompt: str, model: str | None, timeout: float, agent: bool = False) -> str:
        """One model call for a ``prompt``/``agent`` hook (cheap model unless the hook names one).
        Agent hooks run as a single evaluation without a tool loop."""
        from axon.agent import loop as _loop      # looked up there, so a patch of the loop module still applies
        want = model or self.settings.small_model or self.settings.model
        prov = self.provider
        if want != self.settings.model and type(prov).__module__.startswith("axon.providers"):
            try:
                prov = _loop.make_provider(want, self.settings, role="hook")
            except Exception:
                prov, want = self.provider, self.settings.model
        system = [{"type": "text", "text": "You evaluate a lifecycle hook for a coding agent. Follow the instructions "
                                           "and reply with only the JSON object requested."}]

        caller: dict[str, int] = {}

        def call() -> Any:
            caller["thread"] = threading.get_ident()
            with _provider_lock(prov):
                for _ in prov.stream(model=want, system=system, messages=[{"role": "user", "content": prompt}],
                                     tools=[], max_tokens=800, effort="reflex", thinking=False):
                    pass
                return prov.finalize()

        ex = _loop.ThreadPoolExecutor(max_workers=1, thread_name_prefix="axon-hook-llm")
        try:
            turn = interruptible.wait_future(ex.submit(call), timeout=max(1.0, float(timeout)))
        except FuturesTimeout as e:
            raise TimeoutError(str(e)) from e
        except KeyboardInterrupt:
            cancel = getattr(prov, "cancel", None)
            if callable(cancel) and "thread" in caller:
                cancel(caller["thread"])     # Esc: stop the hook's model call too
            raise
        finally:
            ex.shutdown(wait=False)
        try:
            if getattr(turn, "usage", None) is not None:
                cost = _as_float(record_usage(self.ledger, want, turn.usage, source="hook"))
                self._log_usage(want, turn.usage, cost, "hook")
        except Exception:
            pass
        return str(turn.text or "")

    def _hook_mcp_call(self, server: str, tool_name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Run an MCP tool for an ``mcp_tool`` hook through the normal tool registry."""
        try:
            tool = self.registry.get(f"mcp__{server}__{tool_name}")
        except ToolError as e:
            return str(e), True
        ctx = ToolContext(workspace=self.settings.workspace, file_state=self.file_state, todos=self.todos,
                          settings=self.settings, ledger=self.ledger, agent=self, checkpoints=self.checkpoints)
        try:
            return str(tool.run(args, ctx)), False
        except Exception as e:
            return str(e), True

    @staticmethod
    def _hook_tool_output(value: Any) -> str:
        """A hook's ``updatedToolOutput`` as the text the model sees."""
        if isinstance(value, str):
            return value
        if isinstance(value, dict) and isinstance(value.get("stdout"), str):
            err = value.get("stderr")
            return value["stdout"] + (f"\n{err}" if isinstance(err, str) and err else "")
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            return str(value)

    def _apply_permission_updates(self, updates: list[dict[str, Any]]) -> None:
        """``updatedPermissions`` from a PermissionRequest hook: session rules and mode changes
        (other destinations are not written to settings files from a hook)."""
        for upd in updates:
            kind = str(upd.get("type") or "")
            try:
                if kind == "addRules":
                    behavior = str(upd.get("behavior") or "allow")
                    for r in upd.get("rules") or []:
                        spec = str(r.get("toolName") or "")
                        if r.get("ruleContent"):
                            spec = f"{spec}({r['ruleContent']})"
                        if spec and behavior in ("allow", "deny", "ask"):
                            self.permissions.add_session_rule(behavior, spec)
                elif kind == "setMode":
                    mode = {"acceptEdits": "acceptEdits", "plan": "plan", "default": "default", "manual": "default",
                            "bypassPermissions": "bypass", "dontAsk": "dontAsk"}.get(str(upd.get("mode") or ""))
                    if mode:
                        self.set_mode(mode)
            except Exception:
                continue

    def expansion_hook(self, command_name: str, args: str, source: str, prompt: str,
                       expansion_type: str = "slash_command") -> tuple[bool, str, str]:
        """UserPromptExpansion hooks for a typed command that expands into a prompt.
        Returns (allowed, extra_context, message)."""
        res = self._hook("UserPromptExpansion", {
            "expansion_type": expansion_type, "command_name": command_name, "command_args": args,
            "command_source": source, "prompt": prompt})
        if res is None:
            return True, "", ""
        if res.blocked or getattr(res, "stop", False):
            return False, "", res.message or getattr(res, "stop_reason", "") or "blocked by a UserPromptExpansion hook"
        return True, res.additional_context or "", ""

    def model_switch_hook(self, phase: str, from_model: str, to_model: str, requested: str | None = None,
                          source: str = "command") -> tuple[bool, str]:
        """PreModelSwitch (phase "pre": returns (allowed, reason)) / PostModelSwitch (phase "post": the hook's
        context is queued for the next prompt)."""
        payload = {"from_model": from_model, "to_model": to_model, "requested_model": requested, "source": source,
                   "context_tokens": int(self.conversation.token_estimate() or 0) if self.conversation.messages else 0}
        if phase == "pre":
            res = self._hook("PreModelSwitch", payload)
            if res is None:
                return True, ""
            if res.blocked or res.permission_decision in ("deny", "ask") or getattr(res, "stop", False):
                return False, res.message or res.permission_reason or "blocked by a PreModelSwitch hook"
            return True, ""
        res = self._hook("PostModelSwitch", payload)
        if res is not None and res.additional_context:
            self._pending_context.append(f"<system-reminder>\n{res.additional_context}\n</system-reminder>")
        return True, ""

    def _on_async_hook(self, rewake: bool) -> None:
        """A background hook produced output; it is delivered with the next prompt or tool result."""

    def _absorb_async_hooks(self) -> str:
        """Text from finished background hooks (empty when there is none)."""
        h = self.hooks
        if h is None or not hasattr(h, "drain_async"):
            return ""
        try:
            msgs = h.drain_async()
        except Exception:
            return ""
        return "\n\n".join(f"<system-reminder>\n{m}\n</system-reminder>" for m in msgs) if msgs else ""

    @staticmethod
    def _emit_terminal_sequence(seq: str) -> None:
        """Write an allowlisted OSC/BEL sequence a hook returned (``terminalSequence``) to the terminal."""
        import sys
        try:
            if sys.stdout.isatty():
                sys.stdout.write(seq)
                sys.stdout.flush()
        except Exception:
            pass

    @staticmethod
    def _hook_failure(event: str, error: BaseException) -> Any:
        """The hooks for *event* could not be evaluated at all. That is never a silent "allow": a PreToolUse
        failure makes the call ask the user (and with nobody to ask, the call does not run); a PermissionRequest
        failure leaves the prompt to the user. Every other event carries on. The failure is shown as a hook step."""
        from axon.hooks.manager import HookResult
        note = f"{event} hooks could not be evaluated: {type(error).__name__}: {error}"
        res = HookResult(ran=1, warnings=[note])
        if event == "PreToolUse":
            res.permission_decision = "ask"
            res.permission_reason = f"{note}. Its hooks did not check this call, so it needs your approval."
        return res

    # ── session lifecycle ───────────────────────────────────────────
    def _hook(self, event: str, payload: dict[str, Any], tool_use_id: str = "") -> Any:
        if self.hooks is None:
            return None
        try:
            if hasattr(self.hooks, "has") and not self.hooks.has(event):
                return None
            sid = getattr(self.session, "active_session_id", "") or ""
            self.hooks.session_id = sid
            sdir = getattr(self.session, "session_dir", None)
            if sdir is not None and sid:
                self.hooks.transcript_path = str(self.session._file(sid)) if hasattr(self.session, "_file") else str(sdir / f"{sid}.jsonl")
            payload = {"agent_name": self.agent_name, **payload}
            if self.is_subagent:
                payload.setdefault("agent_type", self.agent_name)
            if tool_use_id and event != "PermissionRequest":
                payload.setdefault("tool_use_id", tool_use_id)
            self.hooks.prompt_id = getattr(self, "_prompt_id", "") or ""
            try:
                self.hooks.cwd = str(self.settings.workspace)
            except Exception:
                pass
            res = self.hooks.run(event, payload)
        except Exception as e:  # noqa: BLE001 - a broken hook manager must not take the turn down
            res = self._hook_failure(event, e)
        warnings = list(getattr(res, "warnings", None) or [])
        sysmsg = str(getattr(res, "system_message", "") or "").strip()
        if sysmsg:
            warnings.append(f"hook message: {sysmsg}")
        seq = str(getattr(res, "terminal_sequence", "") or "")
        if seq and not self.is_subagent:
            self._emit_terminal_sequence(seq)
        if getattr(res, "ran", 0):
            try:
                self._emit(HookEvent(
                    event=event,
                    ran=int(res.ran),
                    blocked=bool(res.blocked or getattr(res, "stop", False)),
                    message=str(res.message or getattr(res, "stop_reason", "") or ""),
                    additional_context=str(res.additional_context or ""),
                    permission_decision=getattr(res, "permission_decision", None),
                    warnings=tuple(warnings),
                    tool_name=str(payload.get("tool_name", "")),
                    tool_use_id=tool_use_id,
                ))
            except Exception:
                pass
            try:
                from axon.session.library import preview, record_run
                record_run("hook_run", {
                    "event": event, "ran": int(res.ran), "blocked": bool(res.blocked or getattr(res, "stop", False)),
                    "message": preview(res.message or getattr(res, "stop_reason", "") or ""),
                    "additional_context": preview(res.additional_context or ""),
                    "permission_decision": getattr(res, "permission_decision", None),
                    "warnings": [str(w) for w in warnings], "tool_name": str(payload.get("tool_name", "")),
                    "tool_use_id": tool_use_id,
                }, agent=self)
            except Exception:
                pass
        if warnings and self.settings.verbose:
            import sys
            for w in warnings:
                try:
                    sys.stderr.write(f"  hook warning: {w}\n")
                except Exception:
                    pass
        return res
