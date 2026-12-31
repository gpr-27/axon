"""
The ReAct agent loop: reason -> act -> observe -> iterate.

Invariants enforced here:
  1. Pairing       every tool_use gets exactly one tool_result (errors, interrupts, truncation included)
  2. Batching      all results of one assistant turn go back in ONE message
  3. Verbatim      provider-native assistant content is replayed unchanged
  4. Errors=data   tool failures become error results, never exceptions
  5. Interrupts    Ctrl+C always leaves the conversation valid for the next request
"""
from __future__ import annotations
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor  # noqa: F401  (moved code looks it up here; tests patch it)
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from axon import storage, untrusted
from axon.config import Settings
from axon.agent import evidence
from axon.agent.state import Conversation, FileState, TodoState, record_usage
from axon.agent.state import StopSafeLock  # noqa: F401
from axon.agent import large_input, suggest, turn_record
from axon.agent import budget_pause
from axon.agent.loop_guard import NOTE as LOOP_NOTE, STOP_AT, WARN_AT, LoopGuard
from axon.agent.prompt import build_system
from axon.agent.compaction import compact_if_idle
from axon.agent.context import ContextManager
from axon.agent.trace import (
    AutoContinueEvent,
    LargeInputEvent,
    BudgetEvent,
    CacheStatus,
    CacheTracker,
    MemoryLoadedEvent,
    ToolRationale,
    SteerEvent,
    ThinkingBoost,
    TurnTrace,
    save_trace,
)
from axon.tools.base import is_readonly
from axon.tools.registry import ToolRegistry
from axon.permissions.engine import PermissionEngine
from axon.session.store import SessionStore
from axon.session.ledger import Ledger
from axon.providers.base import (
    AssistantTurn,
    LLMCallStart,
    ThinkingBlock,
    Provider,
    StreamEvent,
    TextBlock,
    TextDelta,
    ToolExecutionResult,
    ToolExecutionStart,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from axon.skills.manager import SkillManager
from axon.hooks.manager import user_interrupted
from axon.session import guide        # early: it notes when this process started
from axon.session.checkpoint import CheckpointManager
# The parts of Agent that live in their own modules. Names other modules and tests take from here are imported back.
from axon.agent.run_state import RunState
from axon.agent import follow_up
from axon.agent.compacting import Compacting  # noqa: F401
from axon.agent.model_call import (  # noqa: F401
    ModelCalls, RETRYABLE_STATUS, _PROVIDER_LOCKS, _PROVIDER_LOCKS_GUARD, _RETRYABLE_NAMES, _SteerAbort,
    _forget_lock_when_collected, _is_retryable, _is_transport_failure, _provider_lock,
)
from axon.agent.tool_exec import ToolExecution, _bash_read_target, _pause_input  # noqa: F401
from axon.agent.turn_common import (  # noqa: F401
    FILE_PATH_KEYS, FILE_TOOLS, INTERRUPTED_NOTE, PARALLEL_SAFE_TOOLS, POST_COMPACT_FILES, POST_COMPACT_FILE_CHARS,
    SHELL_TOOLS, WRITE_TOOLS, _as_float,
)
from axon.agent.turn_hooks import TurnHooks, _stop_hook_cap, classify_stop_failure  # noqa: F401


MAX_THRASH_COMPACTIONS = 2      # compactions in a row that freed too little before the turn stops
STEER_PREFIX = "[User added while you were working]:"
SHOWN_CHARS = 8000        # of a message in the event that shows it


def _as_shown(items: list[Any]) -> tuple[str, ...]:
    return tuple((getattr(it, "echo", "") or it.text)[:SHOWN_CHARS] for it in items)


# The one state line the user sees under a message typed while the agent works (terminal, web and subagent views).
STEER_STATE_TEXT = {
    "interrupt": "interrupting the current answer to include it",
    "tool": "queued \u2014 read when the current tool finishes",
    "next_step": "included in the model's next step",
}
SHELL_CONTEXT_CAP = 30_000
# Step limit: a note goes out with the tool results once this many steps (model calls) are left, and at a
# subagent's limit one last call (no tool may run) asks for its report instead of cutting it off mid-work.
STEP_WARNING_LEFT = 3
STEP_WARNING_SUB = ("[Axon: {left} step{s} left before your step limit ({limit}). Stop exploring soon and write "
                    "your final report.]")
STEP_WARNING_MAIN = ("[Axon: {left} step{s} left before the step limit ({limit}). Finish the current change soon "
                     "and wrap up with a summary.]")
LOOP_WRAP_UP_NOTE = ("[Axon: the same {tool} call was made {times} times with the same result, so this run is stopped. Tools are no longer "
                     "available; do not call any. Write your final report now: what you found, what you did, what is left and what "
                     "kept failing.]")
WRAP_UP_NOTE = ("[Axon: you reached the step limit ({limit} steps). Tools are no longer available; do not call any. "
                "Write your final report now: what you found (exact file paths and line numbers), what you did "
                "(files changed, commands run and their results), and what remains undone or unverified.]")

# Thinking keywords (most specific first) -> effort tier for that turn.
THINK_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("ultrathink", "quantum"),
    ("think harder", "quantum"),
    ("think intensely", "quantum"),
    ("think very hard", "quantum"),
    ("megathink", "synapse"),
    ("think hard", "synapse"),
    ("think deeply", "synapse"),
)
_EFFORT_RANK = {"reflex": 0, "balanced": 1, "synapse": 2, "quantum": 3}


def detect_thinking_keyword(text: str) -> tuple[str, str] | None:
    """(keyword, effort) when the prompt asks for more thinking ("ultrathink", "think hard", ...)."""
    import re
    low = (text or "").lower()
    for kw, effort in THINK_KEYWORDS:
        if re.search(r"(?<![\w-])" + re.escape(kw) + r"(?![\w-])", low):
            return kw, effort
    return None


MAX_OVERFLOW_RETRIES = 2
MAX_OUTPUT_CONTINUATIONS = 3     # times one turn resumes a reply cut off by the output limit
TITLE_RECENT_PROMPTS = 5
TITLE_SNIPPET_CHARS = 300
TITLE_REFRESH_INSTRUCTION = ("Write a 3-6 word title for this coding session, saying what it is about now. Weigh recent "
                             "work most. If the current title still fits, repeat it exactly. Reply with the title only, "
                             "no quotes or punctuation.")


def heuristic_title(prompt: str, limit: int = 50) -> str:
    """Short session title from the first prompt (no LLM): first sentence, markdown stripped."""
    import re
    try:
        from axon.session.store import clean_session_topic
        text = clean_session_topic(prompt)
    except Exception:
        text = " ".join(str(prompt or "").split())
    text = re.sub(r"<[^>]+>[\s\S]*?</[^>]+>", "", text)
    text = re.split(r"(?<=[.!?])\s|\n", text.strip(), maxsplit=1)[0].strip(" .!?:;,")
    if len(text) > limit:
        cut = text.rfind(" ", 0, limit)
        text = text[: cut if cut > limit // 2 else limit].rstrip(" ,;:") + "…"
    return text


def set_terminal_title(title: str) -> None:
    """OSC 0 window title ("axon · <session name>") on interactive terminals."""
    import sys
    try:
        if not (sys.stdout.isatty() and title):
            return
        clean = "".join(ch for ch in title if ch.isprintable())[:80]
        sys.stdout.write(f"\033]0;axon · {clean}\007")
        sys.stdout.flush()
    except Exception:
        pass


def tool_rationales(turn: AssistantTurn, registry: Any = None, previous_tools: list[ToolUseBlock] | None = None) -> dict[str, tuple[str, str]]:
    """Map tool_use id -> (rationale, source). The text is the model's own sentence that best explains
    the call (one naming its arguments or the tool wins; see ``decision.pick_rationale``), from its
    text or else its thinking; otherwise a deterministic tag. Never invented."""
    from axon.agent.decision import pick_rationales
    edited = set()
    for tu in previous_tools or []:
        if tu.name in WRITE_TOOLS and isinstance(tu.input, dict):
            edited.add(str(tu.input.get("path") or tu.input.get("file_path") or ""))
    blocks: list[tuple[str, Any]] = []
    for b in turn.blocks:
        if isinstance(b, TextBlock):
            blocks.append(("text", b.text))
        elif isinstance(b, ThinkingBlock):
            blocks.append(("thinking", b.text))
        elif isinstance(b, ToolUseBlock):
            blocks.append(("tool", (b.id, b.name, b.input)))
    out = pick_rationales(blocks)
    for b in turn.tool_uses:
        if b.id in out:
            continue
        tag = ""
        target = str(b.input.get("path") or b.input.get("file_path") or "") if isinstance(b.input, dict) else ""
        if edited and (b.name == "Bash" or (target and target in edited)):
            tag = "verifies previous edit"
        else:
            try:
                if registry is not None and is_readonly(registry.get(b.name), b.input):
                    tag = "read-only lookup"
            except Exception:
                tag = ""
        if tag:
            out[b.id] = (tag, "heuristic")
    return out


_log = logging.getLogger("axon.agent")
# Provider-call events go to a child logger so `--debug api` selects them (`--debug agent` still does too).
_api_log = logging.getLogger("axon.agent.api")
_DEBUG_SKIP = ("TextDelta", "ThinkingDelta", "ToolArgsDelta")
_API_EVENTS = ("LLMCallStart", "LLMRequestInfo", "LLMCallEnd", "CacheStatus", "ProviderRetry", "RetryEvent")


def _debug_event(agent_name: str, event: Any) -> None:
    name = type(event).__name__
    if name in _DEBUG_SKIP:
        return
    try:
        from dataclasses import asdict, is_dataclass
        data = asdict(event) if is_dataclass(event) else str(event)
        text = json.dumps(data, default=str, ensure_ascii=False)
    except Exception:
        text = repr(event)
    (_api_log if name in _API_EVENTS else _log).debug("[%s] %s %s", agent_name, name, text[:2000])


def make_provider(model: str, settings: Any, role: str = "main") -> Any:
    """provider_for(model, settings, role=...) for a model that may belong to another provider than the main one."""
    from axon.providers.registry import provider_for, settings_for_model
    settings = settings_for_model(model, settings)
    if getattr(settings, "model", model) != model:
        settings = settings.model_copy(update={"model": model})
    try:
        return provider_for(model, settings, role=role)
    except TypeError:
        return provider_for(model, settings)


def _fed_back_fact(t: dict[str, Any]) -> dict[str, Any]:
    """The facts the timeline shows for one tool result fed into the next call (no full output)."""
    return {k: t.get(k) for k in ("id", "name", "target", "lines", "bytes", "tokens", "is_error") if k in t}


def _sync_project_guide(*_args: Any, **_kwargs: Any) -> None:
    """Deprecated no-op. Axon never writes axon.md on its own; /init creates it explicitly."""
    return None


@dataclass
class BackgroundTurn:
    """A turn detached with Ctrl+B: it keeps running on its own thread while the prompt is free."""
    id: str
    prompt: str
    started_at: float
    status: str = "running"          # running | completed | error | interrupted
    ended_at: float = 0.0
    result: Any = None               # TurnResult when finished
    error: str = ""
    log: list[str] = field(default_factory=list)
    reported: bool = False           # the REPL already printed the outcome
    thread: Any = None

    @property
    def elapsed_s(self) -> float:
        return max(0.0, (self.ended_at or time.time()) - self.started_at)

    @property
    def done(self) -> bool:
        return self.status != "running"

    def add_log(self, line: str) -> None:
        self.log.append(line)
        if len(self.log) > 200:
            del self.log[:50]


@dataclass
class TurnResult:
    final_text: str
    stop_reason: str
    iterations: int
    tool_calls_count: int
    usage: Usage
    error: str | None = None
    verification: dict[str, Any] | None = None   # what checked this turn's changes (agent/evidence.py)


class TurnBusyError(RuntimeError):
    """Another turn of this agent runs: the text was not taken. Wait for it and send the text again."""


class Agent(ToolExecution, ModelCalls, Compacting, TurnHooks):
    def __init__(
        self,
        provider: Provider,
        tools: ToolRegistry,
        permissions: PermissionEngine,
        context: ContextManager,
        session: SessionStore,
        ledger: Ledger,
        settings: Settings,
        skills: SkillManager | None = None,
        checkpoints: CheckpointManager | None = None,
        on_event: Callable[[StreamEvent], None] | None = None,
        on_approval: Callable[[str, dict[str, Any], Any], str] | None = None,
        hooks: Any = None,
        agent_name: str = "main",
        extra_system: str = "",
        git_status: str | None = None,
    ) -> None:
        self.provider = provider
        self.registry = tools
        self.permissions = permissions
        self.context = context
        if hasattr(context, "bind"):
            context.bind(self)              # a compaction checkpoint reads the todos, goal, permissions and transcript
        self.session = session
        self.ledger = ledger
        self.settings = settings
        self.skills = skills or SkillManager(settings.workspace)
        self.checkpoints = checkpoints or CheckpointManager(settings.workspace)
        self.on_event = on_event
        self.on_approval = on_approval
        self._stream_cuts = 0            # lost connections this turn went on from
        self._reply_silent = False       # the last reply had no words of its own
        # (call id, text) of a running tool's output so far. A subagent has its own: a screen that shows it sets it there.
        self.on_tool_output: Callable[[str, str], None] | None = None
        self.agent_name = agent_name
        self.is_subagent = agent_name != "main"
        if not self.is_subagent and isinstance(permissions, PermissionEngine):
            permissions.scratch = self.scratch_dir     # writing there is never asked about
        self.extra_system = extra_system
        self.max_retries = 2
        self.retry_backoff_s = 1.0

        self.conversation = Conversation()
        self.file_state = FileState()
        self.todos = TodoState()
        self.todos.bind(self.settings.workspace, lambda: getattr(getattr(self, "session", None), "active_session_id", "") or "")
        from axon.agent.state import MessageQueue
        self.message_queue: MessageQueue = MessageQueue()
        from axon.agent.queue_ops import queue_path
        self.message_queue.bind(lambda: queue_path(self))
        self.renderer: Any = None
        from axon.agent.subagent import SubagentManager
        self.subagents: SubagentManager = SubagentManager()

        if hooks is None:
            try:
                from axon.hooks import HookManager
                hooks = HookManager(settings, settings.workspace)
            except Exception:
                hooks = None
        self.hooks = hooks
        self._install_hook_callbacks()
        self._git_snapshot: str | None = git_status
        self._session_context: str = ""
        self._session_started = False
        self._turn_counter = 0
        self._approval_lock = threading.Lock()
        self.run_state = RunState()         # of the current (or last) turn
        self._partial_results: list[ToolResultBlock | None] = []
        self._last_batch: list[tuple[ToolUseBlock, ToolResultBlock]] = []
        self._batch_cancel = threading.Event()              # set when the user stopped the tools that run now
        self._batch_threads: dict[int, str] = {}            # thread id -> tool it runs
        self._save_early = False                            # keep each finished result at once: a crash must not lose it
        self._last_cut_usage = Usage()
        self._cut_usage = Usage()       # tokens the provider reported before a stream was cut (still billed to the person)
        self._current_turn_prompt = ""
        self._auto_blocked = ""              # auto mode blocked too much and nobody can be asked: why the run ends
        self._user_request = ""              # the person's own last request (never an agent's or a schedule's text)
        self._earlier_requests: list[str] = []          # and the ones before it
        # Set when the last turn ended on a provider error: {"prompt": str, "resume": bool}. /retry uses it.
        self.last_failed_turn: dict[str, Any] | None = None
        self._pending_summary: str | None = None
        self.last_compaction: str | None = None
        self.traces: list[TurnTrace] = []
        self._trace: TurnTrace | None = None
        self._last_call_window: tuple[float, float] = (0.0, 0.0)
        self._batch_parallel = False
        self._held_events: list[Any] | None = None  # subagent events queued while the live monitor is drawn
        self.on_held_event: Callable[[Any], None] | None = None   # told at once about each held event (the web page)
        self.on_held_replay: Callable[[Any], None] | None = None  # replaces on_event when held events are delivered
        self._cache = CacheTracker()
        self._memory: Any = None
        self._memory_text: str | None = None
        self._memory_lock = threading.Lock()
        self._consecutive_compactions = 0
        self._budget_warned: set[str] = set()
        self._notice_marks: set[str] = set()      # budget notices (50, 80, 100 percent) this chat already gave
        self._prev_round_tools: list[ToolUseBlock] = []
        self._rationales: dict[str, tuple[str, str]] = {}
        self._tool_timings: dict[str, float] = {}
        self._answer_waits: dict[str, float] = {}        # call id -> seconds its permission question was open
        self._pending_context: list[str] = []       # `!cmd` output etc., prepended to the next prompt
        self._hook_stop: str = ""                    # set when a hook returned continue:false mid-turn
        self.decline_ends_turn = False               # set where a person answers prompts (the terminal, the web page)
        self._declined: bool = False                 # they answered a prompt with a plain No this turn
        self._prompt_id: str = ""
        self._post_compact_context: str = ""        # files re-read after a compaction
        from axon.context.recent_files import RecentFiles
        self._running_subagents = ""                 # the note on subagents that ran at the last compaction
        self._recent_files = RecentFiles()          # ... and which of those copies are still current
        self._repo_map: str | None = None
        self.started_at = time.time()
        self._titled: bool | None = None            # None = unknown (check the transcript once)
        self._title: str | None = None
        self._title_auto: bool | None = None        # True: Axon wrote the name, so later turns may rewrite it
        self._title_turns = 0
        self.goal: str | None = getattr(settings, "goal", None)   # /goal (P-CMD sets it)
        try:
            from axon.tools.advisor_tool import sync as _advisor_sync
            _advisor_sync(self)         # consult_advisor is advertised only while advisor_model is set
            from axon.features.semindex_tool import sync as _sem_sync
            _sem_sync(self)             # semantic_search is advertised only while enabled and an index exists
        except Exception:
            pass
        self.pending_input: str | None = None       # prefilled into the next prompt (rewind, /diff "a")
        self.title_provider: Any = None             # optional provider for LLM titles (small_model)
        self.suggestions = suggest.SuggestionBox()  # the guessed next prompt, shown as ghost text
        self.suggest_provider: Any = None           # optional provider for it (small_model); built on demand
        # Background turns (Ctrl+B): id -> BackgroundTurn
        self.background_tasks: dict[str, BackgroundTurn] = {}
        self._turn_thread: threading.Thread | None = None
        self._last_cancel_at = 0.0                  # when Esc last interrupted the turn (repeat presses are ignored)
        self._side_provider: Any = None             # a second provider streaming for this turn (compaction)
        self._bg_compact: Any = None                # agent.compaction.BackgroundCompaction (created on first use)
        self._bg_request = threading.Event()
        self._bg_counter = 0
        self._active_bg: BackgroundTurn | None = None

    # ── events / tracing ────────────────────────────────────────────
    def _emit(self, event: Any) -> None:
        if _log.isEnabledFor(logging.DEBUG):
            _debug_event(self.agent_name, event)
        holding = self._held_events          # read once: the view may close while a worker thread is in here
        if holding is not None:
            # The live subagent monitor (or the prompt) owns the screen while it is drawn; worker threads must not print into it.
            holding.append(event)
            # An attached web page draws nothing into the terminal, so the hold must not delay it.
            mirror = getattr(self, "on_held_event", None)
            if mirror is not None:
                try:
                    mirror(event)
                except Exception:
                    pass
            return
        self._deliver(event)

    def _deliver(self, event: Any, show: bool = True, held: bool = False) -> None:
        """Record *event* and show it. *held*: it was held for the monitor, so whoever ``on_held_event`` already
        told must not be told again; ``on_held_replay`` then stands in for ``on_event``."""
        trace = self._trace
        if trace is not None:
            try:
                trace.record(event)
            except Exception:
                pass
        if not show:
            return
        target = (getattr(self, "on_held_replay", None) if held else None) or self.on_event
        if target:
            target(event)

    @property
    def last_trace(self) -> TurnTrace | None:
        return self.traces[-1] if self.traces else None


    def journal(self, kind: str, data: Any = None, sync: bool = False) -> None:
        """Append to the project's activity journal (axon.session.activity); never raises.
        Subagents write to the main project's journal under their own session id."""
        try:
            from axon.session import activity
            ws = None if self.is_subagent else self.settings.workspace
            if self.is_subagent and isinstance(data, dict):
                data = {**data, "agent": self.agent_name}
            activity.record(kind, data, workspace=ws, sync=sync,
                            session_id=str(getattr(self.session, "active_session_id", "") or ""))
        except Exception:
            pass

    def start_session(self, source: str = "startup") -> Any:
        """Fire SessionStart hooks once; their context is added to the system prompt."""
        self._session_started = True
        self._bind_checkpoints()
        if not self.is_subagent:
            self.record_mode()
            try:
                from axon.session import activity
                activity.bind(self, workspace=self.settings.workspace)
            except Exception:
                pass
            self.journal("session_start", {"source": source, "model": self.settings.model, "mode": self.settings.mode,
                                           "workspace": str(self.settings.workspace), "cwd": os.getcwd(),
                                           "transcript": str(getattr(self.session, "active_file", "") or "")})
            if source == "startup":
                # Save a version of every skill/agent/memory/... file that changed outside Axon.
                from axon.session.library import sync_all
                threading.Thread(target=sync_all, args=(self.settings.workspace,), daemon=True,
                                 name="axon-library-sync").start()
        res = self._hook("SessionStart", {"source": source, "model": self.settings.model})
        if res is not None and getattr(res, "additional_context", ""):
            self._session_context = res.additional_context
        if res is not None and getattr(res, "session_title", "") and not self.is_subagent:
            try:
                self.session.rename_session(res.session_title)
            except Exception:
                pass
        if res is not None and getattr(res, "reload_skills", False):
            try:
                self.skills.discover()
            except Exception:
                pass
        if self.hooks is not None and getattr(self.hooks, "has", lambda _e: False)("InstructionsLoaded"):
            try:
                for node in list(getattr(self.memory, "loaded", []) or []):
                    self._hook("InstructionsLoaded", {"file_path": str(getattr(node, "path", "")),
                                                      "load_reason": "session_start",
                                                      "memory_type": str(getattr(node, "reason", ""))})
            except Exception:
                pass
        return res

    def _bind_checkpoints(self) -> None:
        """Persist /rewind snapshots under the active session id."""
        sid = str(getattr(self.session, "active_session_id", "") or "")
        cp = self.checkpoints
        if sid and cp is not None and hasattr(cp, "set_session") and getattr(cp, "session_id", None) != sid:
            try:
                cp.set_session(sid)
            except Exception:
                pass

    def record_mode(self, mode: str | None = None) -> None:
        """Persist the permission mode in the transcript so a resume can restore it."""
        try:
            self.session.append("permission_mode", {"mode": mode or self.settings.mode})
        except Exception:
            pass

    def set_mode(self, mode: str) -> None:
        """Switch the permission mode (settings + permission engine) and record it."""
        previous = self.settings.mode
        if mode == "plan" and previous != "plan":
            self._mode_before_plan = previous
        self.settings = self.settings.model_copy(update={"mode": mode})
        try:
            self.permissions.settings = self.settings
        except Exception:
            pass
        self.record_mode(mode)
        if previous != mode:
            self.journal("mode", {"from": previous, "to": mode})

    def end_session(self, reason: str = "exit") -> Any:
        try:
            return self._hook("SessionEnd", {"reason": reason})
        finally:
            release = getattr(self.session, "release", None)
            if callable(release) and not self.busy:      # a turn that is still being stopped may write once more
                release()

    def _provider_name(self, model: str) -> str:
        """Provider shown next to the model in the timeline; '' when it cannot be determined."""
        try:
            from axon.ui.render import provider_name
            return provider_name(self.settings, model)
        except Exception:
            return ""

    def display_model(self) -> str:
        """The model actually called: an alias such as "opus" or "default" resolved to the real id the
        provider receives (what the timeline, status line and cost should show)."""
        model = str(self.settings.model or "")
        wire = getattr(self.provider, "_wire_model", None)
        if callable(wire):
            try:
                return str(wire(model) or model)
            except Exception:
                pass
        try:
            from axon.providers.catalog import is_model_alias, resolve_model_alias
            if is_model_alias(model):
                return resolve_model_alias(model)
        except Exception:
            pass
        return model

    def notify(self, message: str, notification_type: str = "info", desktop: bool = True) -> Any:
        """Run the Notification hook and, for events that need you, send a desktop notification
        (policy in axon.ui.notify: permission prompts, questions, failures, long turns)."""
        res = self._hook("Notification", {"message": message, "notification_type": notification_type})
        if not self.is_subagent:
            try:
                from axon.features import notify as _notify
                _notify.from_agent_notification(self, notification_type, message)
            except Exception:
                pass
        if desktop and not self.is_subagent:
            try:
                from axon.ui.notify import notify_event
                notify_event(notification_type, message, settings=self.settings)
            except Exception:
                pass
        return res

    def reset_for_new_session(self, session_id: str | None = None) -> str:
        """Completely refresh state for a fresh session."""
        old_id = str(getattr(self.session, "active_session_id", "") or "")
        self.journal("clear", {"old_session": old_id, "messages": len(self.conversation.messages),
                               "transcript": str(getattr(self.session, "active_file", "") or "")}, sync=True)
        self.conversation = Conversation([])
        if isinstance(self.permissions, PermissionEngine):
            self.permissions.seen = untrusted.Seen()      # nothing has been read in the new conversation
        if getattr(self, "ledger", None) is not None:
            self.ledger.clear()
        else:
            self.ledger = Ledger()
        for attr in ("file_state", "todos", "message_queue", "subagents", "checkpoints"):
            obj = getattr(self, attr, None)
            if attr == "message_queue" and hasattr(obj, "detach"):
                obj.detach()              # what waits stays with the session being left
            elif obj is not None and hasattr(obj, "clear"):
                obj.clear()
        self._session_context = ""
        self._user_request = ""
        self._earlier_requests = []
        self.goal_last = None             # a done-when goal belongs to the session that set it
        self.last_failed_turn = None
        self._notice_marks = set()        # the session spend they were about went with the ledger
        self._git_snapshot = None
        self._pending_context = []
        from axon.commands.workspace_cmds import stop_loops
        stop_loops(self)                 # scheduled prompts belong to the session that asked for them
        self._post_compact_context = ""
        self._recent_files.clear()
        self._running_subagents = ""
        try:
            from axon.agent.compaction import cancel_background
            cancel_background(self)          # a summary of the old conversation is of no use in the new one
        except Exception:
            pass
        self._repo_map = None
        self._titled = None
        self._title = None
        self._title_auto = None
        self._title_turns = 0
        self.reload_memory()
        self.traces = []
        self._cache = CacheTracker()
        new_id = self.session.open(session_id)
        self._bind_checkpoints()
        if self._session_started:
            self.start_session("clear")
        return new_id

    # ── extra context: `!` shell output ────────────────────────────
    def add_shell_context(self, command: str, output: str, exit_code: int | None = None) -> str:
        """Record a user-run `!command` so the model sees it with the next prompt (CC bash mode).
        Returns the context block that was queued."""
        out = output or ""
        full_path = ""
        if len(out) > SHELL_CONTEXT_CAP:
            try:
                from axon import storage
                saved = storage.save_full_output(self.settings.workspace, str(getattr(self.session, "active_session_id", "")),
                                                 f"shell {command}", out)
                full_path = str(saved) if saved else ""
            except Exception:
                full_path = ""
            half = SHELL_CONTEXT_CAP // 2
            note = f"; full output: {full_path}" if full_path else ""
            out = f"{out[:half]}\n[... {len(out) - 2 * half:,} characters omitted{note} ...]\n{out[-half:]}"
        code = "" if exit_code is None else f"\n<bash-exit-code>{exit_code}</bash-exit-code>"
        block = (f"<bash-input>{command}</bash-input>\n<bash-stdout>{out.rstrip()}</bash-stdout>{code}\n"
                 "(The user ran this command in the terminal; its output is shown for context.)")
        self._pending_context.append(block)
        try:
            self.session.append("shell_command", {"command": command, "output": out, "exit_code": exit_code,
                                                  **({"full_output": full_path} if full_path else {})})
        except Exception:
            pass
        self._last_shell_full_output = full_path
        return block

    def take_pending_context(self) -> str:
        if not self._pending_context:
            return ""
        text = "\n\n".join(self._pending_context)
        self._pending_context = []
        return text

    # ── background turns (Ctrl+B) ──────────────────────────────────
    @property
    def busy(self) -> bool:
        """True while a turn runs on a worker thread (foreground or backgrounded)."""
        t = self._turn_thread
        return t is not None and t.is_alive()

    def background_current_turn(self) -> BackgroundTurn:
        """Detach the running turn: it keeps working on its thread, its live output is captured into
        ``background_tasks[id].log`` instead of the terminal, approvals are declined (nobody is
        watching), and the foreground waiter returns control to the prompt."""
        if not self.busy:
            raise RuntimeError("no turn is running on a worker thread")
        if self._active_bg is not None and not self._active_bg.done:
            return self._active_bg
        self._bg_counter += 1
        rec = BackgroundTurn(id=f"bg-{self._bg_counter}", prompt=self._current_turn_prompt or "",
                             started_at=time.time(), thread=self._turn_thread)
        self.background_tasks[rec.id] = rec
        self._active_bg = rec
        self._fg_on_event = self.on_event
        self._fg_on_approval = self.on_approval
        self.on_event = self._background_sink(rec)
        self.on_approval = None if self.on_approval is None else self._background_approval
        try:
            from axon.ui.render import _ACTIVE_SPINNERS  # type: ignore[attr-defined]
            for sp in list(_ACTIVE_SPINNERS):
                sp.stop()
        except Exception:
            pass
        self._hook("TaskCreated", {"task_id": rec.id, "task_type": "background_turn", "task_subject": rec.prompt.strip().splitlines()[0][:200] if rec.prompt.strip() else "",
                                    "task_description": rec.prompt[:2000], "prompt": rec.prompt[:2000]})
        guide.note(self)
        self._bg_request.set()
        return rec

    def _background_sink(self, rec: BackgroundTurn) -> Callable[[Any], None]:
        def sink(event: Any) -> None:
            try:
                if mirror := getattr(self, "background_mirror", None):   # a page still follows a turn sent to the background
                    mirror(event)
                if isinstance(event, ToolExecutionStart):
                    rec.add_log(f"{event.name} {json.dumps(event.input, default=str)[:120]}")
                elif isinstance(event, ToolExecutionResult):
                    rec.add_log(("  error: " if event.is_error else "  -> ") + " ".join(str(event.content).split())[:120])
                elif isinstance(event, LLMCallStart):
                    rec.add_log(f"step {event.iteration}: model call")
            except Exception:
                pass
        return sink

    @staticmethod
    def _background_approval(tool: str, args: dict[str, Any], decision: Any) -> str:
        return "deny"

    def _finish_background(self, result: Any, error: BaseException | None) -> None:
        rec = self._active_bg
        if rec is None:
            return
        rec.ended_at = time.time()
        rec.result = result
        if error is not None:
            rec.status = "interrupted" if isinstance(error, KeyboardInterrupt) else "error"
            rec.error = f"{type(error).__name__}: {error}"
        else:
            rec.status = "error" if getattr(result, "stop_reason", "") == "error" else "completed"
        self.on_event = getattr(self, "_fg_on_event", self.on_event)
        self.on_approval = getattr(self, "_fg_on_approval", self.on_approval)
        self._active_bg = None
        self._hook("TaskCompleted", {"task_id": rec.id, "task_type": "background_turn", "status": rec.status,
                                     "task_subject": rec.prompt.strip().splitlines()[0][:200] if rec.prompt.strip() else "",
                                     "last_assistant_message": str(getattr(result, "final_text", "") or "")[:4000]})
        guide.note(self)
        self.notify(f"Background turn {rec.id} {rec.status}", "background_task")

    def run_turn_threaded(self, user_input: str, poll_s: float = 0.1, *, typed_text: str | None = None,
                          origin: str = "unknown") -> TurnResult | None:
        """Run a turn on a worker thread so it can be backgrounded (Ctrl+B) or interrupted.

        Returns the TurnResult, or None when the turn was moved to the background. A Ctrl+C in the
        waiting thread is forwarded to the worker; exceptions from the turn are re-raised here."""
        if self.busy:
            raise TurnBusyError("a turn is already running")
        box: dict[str, Any] = {}
        done = threading.Event()

        def work() -> None:
            try:
                try:
                    said = {"typed_text": typed_text, "origin": origin} if typed_text else {}
                    box["result"] = self.run_turn(user_input, **said)
                except BaseException as e:  # noqa: BLE001 - re-raised in the waiting thread
                    box["error"] = e
                finally:
                    if self._active_bg is not None and threading.current_thread() is self._active_bg.thread:
                        self._finish_background(box.get("result"), box.get("error"))
            except KeyboardInterrupt:
                pass  # an Esc that landed after the turn had finished: nothing left to stop
            finally:
                done.set()

        self._bg_request.clear()
        self._last_cancel_at = 0.0
        t = threading.Thread(target=work, name="axon-turn", daemon=True)
        self._turn_thread = t
        t.start()
        # A cancel that lands after the turn finished can kill the worker before it sets `done`:
        # a dead worker ends the wait too.
        while not done.is_set() and t.is_alive():
            try:
                done.wait(poll_s)
            except KeyboardInterrupt:
                self.cancel_current_turn()
                continue
            if self._bg_request.is_set() and not done.is_set():
                return None
        # ``done`` is set a moment before the thread ends. Until then ``busy`` is still true, and a queued message that
        # starts right now would be refused and lost.
        while t.is_alive():
            try:
                t.join(poll_s)
            except KeyboardInterrupt:
                continue        # the turn is over: there is nothing left to stop
        if "error" in box:
            raise box["error"]
        if "result" not in box:
            raise KeyboardInterrupt()
        return box["result"]

    # A second Esc this soon after the first only aborts the model stream again: another
    # KeyboardInterrupt would land in the clean-up the first one started.
    REPEAT_CANCEL_S = 1.0

    def cancel_current_turn(self) -> bool:
        """Interrupt the running turn: a KeyboardInterrupt is raised inside the worker thread (or in
        the main thread when the turn runs there)."""
        t = self._turn_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            import ctypes
            now = time.monotonic()
            if now - getattr(self, "_last_cancel_at", 0.0) < self.REPEAT_CANCEL_S:
                self._cancel_provider_stream(t.ident)
                return True
            self._last_cancel_at = now
            if run := getattr(self, "run_state", None):
                run.cancel()
            try:
                n = ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(t.ident or 0), ctypes.py_object(KeyboardInterrupt))
            except Exception:
                n = 0
            # The async exception only fires when the worker runs Python code again: abort a model
            # stream blocked in a socket read so it does (Esc / Ctrl+C take effect immediately).
            self._cancel_provider_stream(t.ident)
            return n == 1
        # Only when a turn really runs on the main thread. In the web app the main thread is the server, so a Stop
        # that lands just after a turn ended must do nothing rather than interrupt it and shut the app down.
        if not getattr(self, "_turn_on_main", False):
            return False
        import _thread
        if run := getattr(self, "run_state", None):
            run.cancel()
        _thread.interrupt_main()
        self._cancel_provider_stream(threading.main_thread().ident)
        return True

    def _cancel_provider_stream(self, thread_ident: int | None) -> None:
        for provider in (self.provider, getattr(self, "_side_provider", None)):
            cancel = getattr(provider, "cancel", None)
            if callable(cancel):
                try:
                    cancel(thread_ident)
                except Exception:
                    pass

    # ── session title ──────────────────────────────────────────────
    def _has_title(self) -> bool:
        if self._titled is not None:
            return self._titled
        titled = False
        try:
            from axon.session.store import iter_records
            path = getattr(self.session, "active_file", None)
            if path is not None and path.is_file():
                titled = any(r.get("type") == "session_rename" for r in iter_records(path))
        except Exception:
            titled = False
        self._titled = titled
        return titled

    def reload_title(self) -> str:
        """Read the name back from the transcript (after a resume), keeping whether Axon or the user chose it."""
        self._titled = self._title = self._title_auto = None
        return self.session_title

    def mark_titled(self, title: str | None = None) -> None:
        """The user named the session: automatic titles leave it alone from now on."""
        self._titled = True
        self._title_auto = False
        if title:
            self._title = title

    @property
    def session_title(self) -> str:
        """The session's name (/rename, -n or auto title); "" when untitled."""
        if self._title is None:
            title = ""
            auto = False
            try:
                from axon.session.store import iter_records
                path = getattr(self.session, "active_file", None)
                if path is not None and path.is_file():
                    for r in iter_records(path):
                        if r.get("type") == "session_rename" and isinstance(r.get("data"), dict):
                            title = str(r["data"].get("title") or "")
                            auto = bool(r["data"].get("auto"))
            except Exception:
                title = ""
            self._title = title
            self._title_auto = auto
            if title:
                self._titled = True
        return self._title

    def maybe_auto_title(self, prompt: str) -> str | None:
        """After the first turn, name the session from its prompt unless the user named it.
        Uses ``title_provider`` (small_model) when set, else a cheap heuristic."""
        if self.is_subagent or not getattr(self.settings, "auto_title", True) or self._has_title():
            return None
        title = ""
        if self.title_provider is not None:
            title = self._llm_title(prompt)
        title = title or heuristic_title(prompt)
        return self._apply_title(title, auto=True)

    def _apply_title(self, title: str, auto: bool = False) -> str | None:
        """Save *title* as the session's name and show it in the terminal title."""
        if not title:
            return None
        try:
            title = self.session.rename_session(title, auto=auto)
        except Exception:
            return None
        self._titled = True
        self._title = title
        self._title_auto = auto
        set_terminal_title(title)
        return title

    def _title_in_two_steps(self, prompt: str) -> None:
        """Name the session now from the first words of the prompt, then let the model write a better title in
        the background. The first title is saved at once, so a process that ends early still leaves a title."""
        first = self._apply_title(heuristic_title(prompt), auto=True)
        if first is None:
            return
        threading.Thread(target=self._upgrade_title, args=(prompt, first), daemon=True, name="axon-title").start()

    def _upgrade_title(self, prompt: str, first: str) -> None:
        better = self._llm_title(prompt)
        if better and better != first and self._title == first:      # the user has not renamed it meanwhile
            self._apply_title(better, auto=True)

    def _title_refresh_due(self) -> bool:
        """Automatic titles are rewritten on turn 3 and then every ``title_refresh_turns`` turns."""
        every = int(getattr(self.settings, "title_refresh_turns", 5) or 0)
        if every <= 0 or self.is_subagent or self.title_provider is None:
            return False
        if not getattr(self.settings, "auto_title", True) or not self.session_title or not self._title_auto:
            return False
        return self._title_turns == 3 or self._title_turns % every == 0

    def _refresh_title(self, current: str, prompts: list[str], answer: str) -> None:
        """Rewrite an automatic title so it says what the session is about now."""
        lines = [f"Current title: {current}", "Recent user messages, oldest first:"]
        lines += [f"- {' '.join(p[:TITLE_SNIPPET_CHARS].split())}" for p in prompts[-TITLE_RECENT_PROMPTS:]]
        lines.append(f"Latest answer: {' '.join(str(answer)[:TITLE_SNIPPET_CHARS].split())}")
        better = self._llm_title("\n".join(lines), instruction=TITLE_REFRESH_INSTRUCTION)
        if better and better != current and self._title == current and self._title_auto:
            self._apply_title(better, auto=True)

    def _after_turn_title(self, user_input: str, result: TurnResult) -> None:
        """Name a new session, or keep an automatic name up to date with the work."""
        if self.is_subagent or not getattr(self.settings, "auto_title", True) or user_input.lstrip().startswith("/"):
            return
        self._title_turns += 1
        if not self._has_title():
            if self.title_provider is not None:
                self._title_in_two_steps(user_input)
            else:
                self.maybe_auto_title(user_input)
        elif self._title_refresh_due():
            prompts = suggest.earlier_user_messages(self.conversation.messages) + [user_input]
            threading.Thread(target=self._refresh_title, args=(self.session_title, prompts, result.final_text),
                             daemon=True, name="axon-title").start()

    def _current_title_provider(self, model: str, cached: Any) -> Any:
        """The cached title provider was built at startup; rebuild it so it follows a provider switch."""
        try:
            return make_provider(model, self.settings, role="title")
        except Exception:
            return cached

    def _llm_title(self, prompt: str, instruction: str = "") -> str:
        prov = self.title_provider
        model = self.settings.model
        if type(prov).__module__.startswith("axon.providers"):
            prov = self._current_title_provider(model, prov)
        system = [{"type": "text", "text": instruction or "Write a 3-6 word title for a coding session that starts with the user "
                                           "message below. Reply with the title only, no quotes or punctuation."}]
        try:
            with _provider_lock(prov):
                for _ in prov.stream(model=model, system=system, messages=[{"role": "user", "content": prompt[:2000]}],
                                     tools=[], max_tokens=48, effort="reflex", thinking=False):
                    pass
                turn = prov.finalize()
            if getattr(turn, "usage", None) is not None:
                cost = _as_float(record_usage(self.ledger, model, turn.usage, source="title"))
                self._log_usage(model, turn.usage, cost, "title")
            text = " ".join(str(turn.text or "").split()).strip("\"'. ")
            return text[:60]
        except Exception:
            return ""

    # ── next-prompt suggestion ─────────────────────────────────────
    @property
    def next_suggestion(self) -> str:
        """The guessed next prompt ("" when there is none)."""
        return self.suggestions.text

    def _maybe_suggest(self, user_input: str, result: TurnResult) -> None:
        """After a normal final answer, guess the user's next message in a background thread."""
        box = self.suggestions
        if self.is_subagent or not box.live or not getattr(self.settings, "prompt_suggestions", True):
            return
        if result.stop_reason != "end_turn" or not str(result.final_text or "").strip():
            return
        if user_input.lstrip().startswith("/"):
            return
        earlier = suggest.earlier_user_messages(self.conversation.messages)
        ticket = box.start()
        threading.Thread(target=self._suggestion_worker, args=(ticket, user_input, result.final_text, earlier),
                         daemon=True, name="axon-suggest").start()

    def _suggestion_worker(self, ticket: int, user_input: str, answer: str, earlier: list[str]) -> None:
        text = ""
        try:
            if self.suggestions.is_current(ticket):
                text = self._llm_suggestion(user_input, answer, earlier)
        except Exception:
            text = ""
        self.suggestions.finish(ticket, text)

    def _suggestion_provider(self, model: str) -> Any:
        """The small model's provider, rebuilt each time so it follows a provider switch."""
        cached = self.suggest_provider
        if cached is not None and not type(cached).__module__.startswith("axon.providers"):
            return cached
        try:
            return make_provider(model, self.settings, role="suggest")
        except Exception:
            return cached

    def _llm_suggestion(self, user_input: str, answer: str, earlier: list[str]) -> str:
        model = self.settings.small_model or self.settings.model
        prov = self._suggestion_provider(model)
        if prov is None:
            return ""
        system, messages = suggest.build_request(user_input, answer, earlier)
        with _provider_lock(prov):
            for _ in prov.stream(model=model, system=system, messages=messages, tools=[],
                                 max_tokens=suggest.MAX_TOKENS, effort="reflex", thinking=False):
                pass
            turn = prov.finalize()
        if getattr(turn, "usage", None) is not None:
            cost = _as_float(record_usage(self.ledger, model, turn.usage, source="suggest"))
            self._log_usage(model, turn.usage, cost, "suggest")
        return suggest.clean_reply(str(turn.text or ""), self._command_names())

    def _command_names(self) -> set[str]:
        try:
            from axon.commands.registry import list_command_names
            return {name.lstrip("/").lower() for name, _ in list_command_names(agent=self)}
        except Exception:
            return set()

    def get_combined_cost(self) -> Decimal:
        """Combined session cost (main agent plus all subagents)."""
        total = self.ledger.total()
        try:
            if hasattr(self.session, "load_ledger"):
                parent_id = self.session.active_session_id.rsplit("_sub_", 1)[0]
                s_ledger = self.session.load_ledger(parent_id, self.settings.model, include_subagents=True)
                if s_ledger and s_ledger.total() > Decimal("0"):
                    return max(total, s_ledger.total())
        except Exception:
            pass
        return total

    def get_combined_tokens(self) -> int:
        total = self.ledger.total_tokens()
        try:
            if hasattr(self.session, "load_ledger"):
                parent_id = self.session.active_session_id.rsplit("_sub_", 1)[0]
                s_ledger = self.session.load_ledger(parent_id, self.settings.model, include_subagents=True)
                if s_ledger:
                    return max(total, s_ledger.total_tokens())
        except Exception:
            pass
        return total

    # ── prompt assembly ─────────────────────────────────────────────
    def scratch_dir(self, create: bool = False) -> Path | None:
        """The session's folder for temporary files; subagents share the lead's."""
        lead = self
        while getattr(lead, "parent_agent", None) is not None:
            lead = lead.parent_agent
        sid = str(getattr(lead.session, "active_session_id", "") or "")
        if not sid:
            return None
        from axon import storage
        try:
            return storage.scratch_dir(lead.settings.workspace, sid, create=create)
        except OSError:
            return None

    def system_blocks(self) -> list[dict[str, Any]]:
        if self._git_snapshot is None:
            from axon.agent.prompt import git_snapshot
            self._git_snapshot = git_snapshot(self.settings.workspace)
        skills = list(self.skills.skills.values()) if self.skills is not None else []
        blocks = build_system(
            self.settings,
            self.registry,
            skills,
            git_status=self._git_snapshot,
            session_context=self._session_context,
            memory_text=self.memory_text(),
            repo_map=self.repo_map_text(),
            scratch=self.scratch_dir() is not None,
        )
        self._refresh_recent_files()
        if self._post_compact_context:
            blocks.append({"type": "text", "text": self._post_compact_context})
        facts = self.context.server_facts(self.conversation) if hasattr(self.context, "server_facts") else ""
        if facts:
            blocks.append({"type": "text", "text": facts})
        goal_txt = self._goal_section()
        if goal_txt:
            blocks.append({"type": "text", "text": goal_txt})
        if self.extra_system:
            blocks.append({"type": "text", "text": f"## Your role ({self.agent_name})\n\n{self.extra_system}"})
        return blocks

    @property
    def active_goal(self) -> str:
        g = getattr(self, "goal", None) or getattr(self.settings, "goal", None)
        return str(g).strip() if g else ""

    def _goal_section(self) -> str:
        if self.is_subagent or not self.active_goal:
            return ""
        try:
            from axon.commands.prefs_cmds import goal_prompt_section
            return str(goal_prompt_section(self) or "")
        except (ImportError, AttributeError):
            return f"# Session goal\nThe user set this goal for the session: {self.active_goal}"

    def repo_map_text(self) -> str:
        """Repo map block, computed once per session (and after compaction) to keep the prompt cache warm."""
        if self._repo_map is None:
            if self.is_subagent or not getattr(self.settings, "repo_map", False):
                self._repo_map = ""
            else:
                from axon.agent.prompt import repo_map_block
                self._repo_map = repo_map_block(self.settings)
        return self._repo_map

    @property
    def memory(self) -> Any:
        """The MemoryLoader (startup memory is read once and held until /clear or compaction)."""
        if self._memory is None:
            from axon.agent.memory import MemoryLoader
            loader = MemoryLoader(
                self.settings.workspace,
                instruction_files=str(getattr(self.settings, "instruction_files", "axon-md-or-agents-md")),
                auto_memory=bool(getattr(self.settings, "auto_memory", True)),
                excludes=list(getattr(self.settings, "memory_excludes", []) or []),
            )
            try:
                loader.load_startup()
            except Exception:
                pass
            self._memory = loader
        return self._memory

    def memory_text(self) -> str:
        if self._memory_text is None:
            try:
                from axon.agent.memory import render_memory_context
                self._memory_text = render_memory_context(self.settings.workspace, loader=self.memory)
            except Exception:
                self._memory_text = ""
        return self._memory_text

    def reload_memory(self) -> None:
        self._memory = None
        self._memory_text = None

    def tool_schemas(self) -> list[dict[str, Any]]:
        return self.registry.schemas(provider_style="anthropic" if self.provider.name == "anthropic" else "openai")

    def _tool_search_hints(self) -> dict[str, Any]:
        """Deferred tool definitions for the Anthropic server-side tool search (the provider applies them only on the
        official host and a supported model; every other provider keeps the client-side ToolSearch)."""
        try:
            if self.provider.name != "anthropic":
                return {}
            from axon.providers import toolsearch
            if toolsearch.mode(self.settings) == "off" or not toolsearch.supported(self.settings.model):
                return {}
            defs = toolsearch.deferred_defs(self.registry)
            if defs:
                toolsearch.reveal_all(self.registry)   # a call the server-side search unlocked must be runnable
            return {"deferred_defs": defs}
        except Exception:
            return {}

    def _max_output_tokens(self) -> int:
        try:
            from axon.providers.registry import get_max_output
            cap = get_max_output(self.settings.model, default=min(int(self.settings.max_tokens), 32_000))
        except Exception:
            cap = int(self.settings.max_tokens)
        return max(256, min(int(self.settings.max_tokens), int(cap)))

    def _encoder(self) -> Any:
        return self.provider.encode_tool_results if self.provider.name != "anthropic" else None


    # ── main loop ───────────────────────────────────────────────────
    def run_turn(self, user_input: str, *, typed_text: str | None = None, origin: str = "unknown") -> TurnResult:
        """Run the ReAct loop until the model stops, a limit is hit, or the user interrupts.

        ``typed_text`` is what a person typed, without anything code added to ``user_input`` (files, page text,
        command templates); ``origin`` is "user" only then. Automatic memory reads nothing else."""
        on_main = threading.current_thread() is threading.main_thread()
        self._typed_text = typed_text if origin == "user" else None        # for this turn only
        if on_main:
            self._turn_on_main = True           # cancel_current_turn may interrupt the main thread only now
        try:
            return self._traced_turn(user_input)
        finally:
            self._typed_text = None
            from axon.agent import refusal as _refusal
            _refusal.restore(self)          # a one-off refusal fallback lasts for this turn only
            if on_main:
                self._turn_on_main = False

    def _traced_turn(self, user_input: str) -> TurnResult:
        self._turn_counter += 1
        if not self.is_subagent:
            self.suggestions.clear()               # last turn's guess is stale now
        if not self.is_subagent:
            try:
                from axon.features.insights import sync_pins
                sync_pins(self)                    # pins of a resumed session, before anything is trimmed
            except Exception:
                pass
        trace = TurnTrace(
            turn=len(self.traces) + 1,
            prompt=user_input,
            model=self.settings.model,
            mode=self.settings.mode,
            agent_name=self.agent_name,
        )
        self.traces.append(trace)
        self._trace = trace
        self.run_state = RunState()
        result: TurnResult | None = None
        self._full_outputs: dict[str, str] = {}
        self._call_meta: dict[str, Any] = {}
        self._think_blocks: list[float] = []
        by = self.__dict__.get("_turn_origin") or ("schedule" if self._model_written_prompt_flag() else "user")
        self.journal("turn_start", {"turn": trace.turn, "prompt": user_input, "model": self.settings.model,
                                    "mode": self.settings.mode,
                                    "asked": (self._typed_text or user_input) if by == "user" else ""})   # the person's own words
        boost = self._apply_thinking_boost(user_input)
        turn_error: BaseException | None = None
        evidence.start_turn(self)
        try:
            result = self._run_turn(user_input)
            return result
        except BaseException as e:
            turn_error = e
            if isinstance(e, KeyboardInterrupt):
                # An interrupt between recording tool calls and running them leaves them unanswered.
                try:
                    self.conversation.repair()
                except Exception:
                    pass
            raise
        finally:
            verification = evidence.finish(self)
            if result is not None:
                result.verification = verification
            user_interrupted(self, turn_error, result)
            self.run_state.finish(result.stop_reason if result is not None else "", turn_error)
            self.message_queue.requeue_uncommitted()
            try:
                u = result.usage if result is not None else None
                end = {
                    "turn": trace.turn,
                    "stop_reason": result.stop_reason if result is not None else (
                        "interrupted" if isinstance(turn_error, KeyboardInterrupt) or turn_error is None else "exception"),
                    "error": (str(result.error or "")[:2000] if result is not None else
                              (f"{type(turn_error).__name__}: {turn_error}"[:2000] if turn_error is not None
                               and not isinstance(turn_error, KeyboardInterrupt) else "")),
                    "iterations": result.iterations if result is not None else None,
                    "tool_calls": result.tool_calls_count if result is not None else None,
                    "input_tokens": int(getattr(u, "input", 0) or 0) if u is not None else int(trace.input_tokens or 0),
                    "output_tokens": int(getattr(u, "output", 0) or 0) if u is not None else int(trace.output_tokens or 0),
                    "cost_usd": round(float(trace.cost or 0.0), 6),
                    "duration_s": round(time.time() - float(trace.started_at or time.time()), 3),
                    "answer": (result.final_text or "")[:500] if result is not None else "",
                }
                self.journal("turn_end", end, sync=True)
                self._turn_seconds = end["duration_s"]
                if not self.is_subagent:
                    turn_record.save(self, end, user_input, result)
            except Exception:
                pass
            guide.note(self)
            if boost is not None:
                try:
                    self.settings = self.settings.model_copy(update={"effort": boost[0], "thinking": boost[1]})
                except Exception:
                    pass
            try:
                self.checkpoints.commit_turn_snapshot(self._turn_counter)
            except Exception:
                pass
            trace.finish(result.final_text if result else INTERRUPTED_NOTE, result.stop_reason if result else "interrupted")
            self._trace = None
            if not self.is_subagent:
                save_trace(self.settings.workspace, getattr(self.session, "active_session_id", ""), trace)
                if result is not None:
                    self._after_turn(user_input, result)

    def _apply_thinking_boost(self, user_input: str) -> tuple[Any, bool] | None:
        """``ultrathink`` / ``think hard`` in the prompt raise effort and force thinking for this turn.
        Returns the previous (effort, thinking) to restore, or None when nothing changed."""
        hit = detect_thinking_keyword(user_input)
        if hit is None:
            return None
        kw, effort = hit
        prev_effort, prev_thinking = self.settings.effort, bool(self.settings.thinking)
        new_effort = effort if _EFFORT_RANK.get(effort, 0) > _EFFORT_RANK.get(str(prev_effort), 0) else prev_effort
        if new_effort == prev_effort and prev_thinking:
            self._emit(ThinkingBoost(keyword=kw, effort=str(prev_effort), previous_effort=str(prev_effort)))
            return None
        try:
            self.settings = self.settings.model_copy(update={"effort": new_effort, "thinking": True})
        except Exception:
            return None
        self._emit(ThinkingBoost(keyword=kw, effort=str(new_effort), previous_effort=str(prev_effort)))
        return prev_effort, prev_thinking

    def _after_turn(self, user_input: str, result: TurnResult) -> None:
        try:
            from axon.features import notify as _notify
            _notify.turn_finished(self, result)
        except Exception:
            pass
        if result.stop_reason == "error":
            detail = str(result.error or result.final_text)[:2000]
            self._hook("StopFailure", {"error": classify_stop_failure(detail), "error_details": detail,
                                       "last_assistant_message": result.final_text[:4000]})
            return
        if result.stop_reason in ("blocked", "budget_exceeded"):
            return
        if str(result.final_text or "").strip():
            self._hook("MessageDisplay", {"message": str(result.final_text)[:4000]})
        self._maybe_suggest(user_input, result)
        said = (self._typed_text or "").lstrip()
        # named after the words, not the files an @mention put into them; a dropped path ("/Users/…/a.png what is this?") is no command
        self._after_turn_title(user_input if said[:1] in ("", "/") else said, result)

    # what the agent is doing right now, for steer messages: "streaming" (a model call that has not started a
    # tool call), "tool_call" (the model is writing tool calls), "tools" (tools run) or "idle"
    _phase: str = "idle"
    budget_pause: dict[str, Any] | None = None       # set when a spend cap paused the work (see agent.budget_pause)
    _task_tracker: Any = None                        # estimate of what the task budget's countdown has used this turn
    _steer_abort: bool = False
    _steer_shown: bool = True
    # Guards that keep a steer interrupt from ever hurting a request: never abort a call that has only just
    # started (connection / headers phase), and at most one abort per STEER_MIN_GAP_S (extra messages merge into
    # the pending steer and are read at the next boundary).
    STEER_MIN_AGE_S = 1.0
    STEER_MIN_GAP_S = 2.0
    _call_gen: int = 0                  # id of the model call that is streaming (a watcher only acts on its own)
    _call_started: float = 0.0          # monotonic start of that call
    _stream_events: int = 0             # events that call has yielded so far
    _last_steer_abort: float = -1e9     # monotonic time of the last interrupt
    _after_steer: bool = False          # the previous call of this turn was cut by a steer
    _steer_paused: bool = False         # kill switch: set after a steer-interrupted request failed (this session)

    def steer_interrupts_on(self) -> bool:
        return bool(getattr(self.settings, "steer_interrupts", True)) and not self._steer_paused

    def _steer_ready(self, gen: int) -> bool:
        """True when a typed message may cut call *gen* right now."""
        if gen != self._call_gen or self._phase != "streaming" or not self._steer_pending():
            return False
        now = time.monotonic()
        if now - self._last_steer_abort < self.STEER_MIN_GAP_S:
            return False
        return self._stream_events > 0 or now - self._call_started >= self.STEER_MIN_AGE_S

    def steer_state(self) -> str:
        """How a message typed now reaches the model: "interrupt" (the running answer is cut and the message read
        at once), "tool" (it waits for the current tool call to finish) or "next_step" (read at the next step)."""
        if self._phase == "streaming" and self.steer_interrupts_on():
            return "interrupt"
        if self._phase in ("tool_call", "tools"):
            return "tool"
        return "next_step"

    def _steer_pending(self) -> bool:
        """Has the person typed something? Only that may cut a streaming answer: a subagent's report, a lead's
        message or a scheduled prompt waits for the next step."""
        has = getattr(getattr(self, "message_queue", None), "has_steer", None)
        try:
            return bool(has("user")) if callable(has) else False
        except Exception:
            return False

    def drain_steer_messages(self) -> list[Any]:
        """Messages that arrived mid-turn (queue items flagged steer=True), removed from the queue. What the
        person typed among them becomes part of their request."""
        q = getattr(self, "message_queue", None)
        drain = getattr(q, "drain_steer", None)
        if not callable(drain):
            return []
        try:
            items = [it for it in drain() if str(getattr(it, "text", "")).strip()]
            self._steer_shown = bool(items) and all(getattr(it, "shown", False) for it in items)
            return items
        except Exception:
            return []

    def _note_user_request(self, text: str, add: bool = False) -> None:
        """Remember what the person asked, in their own words: the auto-mode classifier reads only this."""
        before = str(getattr(self, "_user_request", "") or "")
        if before and not add:
            self._earlier_requests = [*self._earlier_requests[-49:], before]
        self._user_request = f"{before}\n{text}" if add and before else text

    def _steer_note(self, items: list[Any]) -> str:
        """The items as the model reads them: each kind of sender has its own wording. Text the person typed is
        added to their request here, at the moment the model gets it."""
        from axon.agent.state import LEAD_NOTE, SCHEDULE_NOTE, agent_items_text
        parts: list[str] = []
        agents = [it for it in items if getattr(it, "origin", "user") in ("agent", "system") and getattr(it, "sender", "") != "lead"]
        for it in items:
            origin = getattr(it, "origin", "user")
            if origin == "user":
                self._note_user_request(it.text, add=True)
                parts.append(f"{STEER_PREFIX} {it.text}")
            elif origin == "schedule":
                parts.append(f"{SCHEDULE_NOTE} {it.text}")
            elif getattr(it, "sender", "") == "lead":
                parts.append(f"{LEAD_NOTE} {it.text}")
        if agents:
            parts.append(("\n" if parts else "") + agent_items_text(agents))
        return "\n".join(parts)

    def _steer_interrupt(self, turn: AssistantTurn, call_model: str, cost: float, t0: float, t1: float, iteration: int) -> bool:
        """The model call was cut because the user typed while it streamed (no tool call had started). Keep the
        streamed text as a normal assistant message (or drop it when empty) and add the typed messages as one user
        turn, so the next call, in this same turn, answers them. False when nothing was waiting after all."""
        items = self.drain_steer_messages()
        if not items:
            return False
        texts = [it.text for it in items]
        kept = bool(turn.blocks) and bool((turn.text or "").strip())
        if kept:
            self.conversation.append_assistant(turn)
            try:
                self.session.append_turn(turn, model=call_model, cost=cost, duration_s=max(0.0, t1 - t0),
                                         call=self._call_meta, thinking_s=list(self._think_blocks))
            except TypeError:
                self.session.append_turn(turn)
        note = ("Your previous reply was cut off here so you can read this; do not repeat what you already wrote."
                if kept else "Your unfinished reply was discarded so you can read this.")
        msg = f"{self._steer_note(items)}\n\n({note})"
        if kept:
            self.conversation.append_user(msg, attach_images=False)
        else:
            self._merge_user_note(msg)
        self.session.append_user(msg)
        self.message_queue.commit()
        self._emit(SteerEvent(count=len(texts), texts=_as_shown(items), iteration=iteration,
                              mode="interrupt", shown=self._steer_shown))
        self.journal("steer", {"action": "interrupted", "texts": texts, "iteration": iteration, "kept_text": kept,
                               "typed": [it.text for it in items if it.origin not in ("system", "schedule")]})
        try:
            for it in items:
                if it.origin != "system":
                    self.session.append("steer_message", {"text": it.text, "iteration": iteration, "mode": "interrupt"})
        except Exception:
            pass
        return True

    def _deliver_steer(self, results: list[ToolResultBlock], iteration: int) -> list[ToolResultBlock]:
        """Append mid-turn user messages to the last tool result of this round (same user message,
        so tool_use/tool_result pairing and role alternation stay valid for every provider)."""
        items = self.drain_steer_messages()
        if not items or not results:
            if items:  # nothing to attach to: put them back for the next turn, still marked with who sent them
                self.message_queue.put_back(items)
            return results
        texts = [it.text for it in items]
        results = self._with_note(results, self._steer_note(items))
        self._emit(SteerEvent(count=len(texts), texts=_as_shown(items), iteration=iteration,
                              mode="next_step", shown=self._steer_shown))
        said = [it.text for it in items if it.origin not in ("system", "schedule")]
        self.journal("steer", {"action": "delivered", "texts": texts, "iteration": iteration, "typed": said})
        if said:
            guide.sent(self, "\n".join(said))
        try:
            for it in items:             # a steer_message record is shown as the person's words
                if it.origin != "system":
                    self.session.append("steer_message", {"text": it.text, "iteration": iteration})
        except Exception:
            pass
        return results

    @staticmethod
    def _with_note(results: list[ToolResultBlock], note: str) -> list[ToolResultBlock]:
        """*note* appended to the last tool result (same user message: pairing and alternation stay valid)."""
        if not results:
            return results
        last = results[-1]
        return results[:-1] + [ToolResultBlock(tool_use_id=last.tool_use_id, content=f"{last.content}\n\n{note}",
                                               is_error=last.is_error, images=last.images)]

    def _merge_user_note(self, note: str) -> Callable[[], None]:
        """Add *note* as user text after the last message without breaking provider rules: merged into a trailing
        user message (Anthropic tool_result blocks come first, then the text), else a new user message (after
        OpenAI role=tool results). Returns a function that takes the note out again."""
        msgs = self.conversation.messages
        last = msgs[-1] if msgs else None
        merged = last is not None and last.get("role") == "user" and isinstance(last.get("content"), (str, list))
        if merged:
            c = last["content"]
            new = {**last, "content": f"{c}\n\n{note}" if isinstance(c, str) else list(c) + [{"type": "text", "text": note}]}
            msgs[-1] = new
        else:
            new = {"role": "user", "content": note}
            msgs.append(new)

        def restore() -> None:
            ms = self.conversation.messages
            idx = next((i for i, m in enumerate(ms) if m is new), None)
            if idx is not None and merged:
                ms[idx] = last
            elif idx is not None:
                del ms[idx]
        return restore


    def _budget_notices(self) -> None:
        """A quiet notice, once each, when the session, daily or monthly budget reaches 50, 80 and 100 percent."""
        try:
            from axon.features import cost_forecast as cf
            for n in cf.due_notices(self.settings, self.settings.workspace, float(self.ledger.total()), self._notice_marks):
                self._emit(BudgetEvent(scope=n["scope"], action="notice", spent_usd=n["spent"], projected_usd=0.0,
                                       limit_usd=n["limit"], model=self.settings.model, message=n["message"], percent=n["step"]))
        except Exception:
            pass

    def _step_limit_wrap_up(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]],
                            iterations: int, last_round: list[dict[str, Any]], user_input: str,
                            note: str = "") -> tuple[str | None, Usage]:
        """At the step limit, one last call that asks for the final report (found / did / left undone) instead of
        losing the work. The tool definitions are still sent (Anthropic rejects tool_use history without them, and
        the prompt cache stays warm) but the note forbids calls and any that come back are dropped unexecuted.
        Returns (report or None when the call failed or wrote nothing, usage of the call)."""
        limit = max(1, int(self.settings.max_iterations))
        note = note or WRAP_UP_NOTE.format(limit=limit)
        restore = self._merge_user_note(note)
        iteration = iterations + 1
        try:
            self.context.prepare(self.conversation, system_blocks, tool_schemas, model=self.settings.model)
            tokens_in = self.context.projected_tokens(self.conversation, system_blocks, tool_schemas)
            self._emit(LLMCallStart(iteration=iteration, max_iterations=self.settings.max_iterations,
                                    model=self.display_model(), message_count=len(self.conversation.messages),
                                    tokens_in=tokens_in, tools_ingested=list(last_round), user_prompt=user_input,
                                    mode=self.settings.mode))
            self._think_blocks = []
            self._call_meta = {"message_count": len(self.conversation.messages), "tokens_in": tokens_in,
                               "provider": self._provider_name(self.display_model()),
                               "fed_back": [_fed_back_fact(t) for t in last_round], "wrap_up": True,
                               "tool_count": len(tool_schemas), "prompt_tools": self._prompt_tools_active()}
            try:
                fingerprint = self._cache.fingerprint(self.settings.model, str(self.settings.effort), system_blocks, tool_schemas, self.conversation.messages)
            except Exception:
                fingerprint = None
            self._no_steer_interrupt = True        # the report at the step limit is not cut short
            try:
                turn, outcome, err = self._call_model(system_blocks, tool_schemas, iteration)
            finally:
                self._no_steer_interrupt = False
            cost, call_model = self._record_call(turn, outcome, err, iteration, fingerprint, tokens_in)
        except Exception:
            restore()
            return None, Usage()
        usage = turn.usage if turn is not None else Usage()
        text = (turn.text or "").strip() if turn is not None and outcome in ("ok", "cut") else ""
        if not text:
            restore()
            return None, usage
        clean = turn if not turn.tool_uses else AssistantTurn(blocks=[TextBlock(text=text)], stop_reason="end_turn",
                                                              usage=turn.usage, model=turn.model)
        self.conversation.append_assistant(clean)
        t0, t1 = self._last_call_window
        try:
            # A typed record, not a user message: a resumed session replays results -> report, which stays valid.
            self.session.append("step_limit", {"limit": limit, "note": note})
        except Exception:
            pass
        try:
            self.session.append_turn(clean, model=call_model, cost=cost, duration_s=max(0.0, t1 - t0),
                                     call=self._call_meta, thinking_s=list(self._think_blocks))
        except TypeError:
            self.session.append_turn(clean)
        self.journal("step_limit", {"limit": limit, "report_chars": len(text), "dropped_tool_calls": len(turn.tool_uses)})
        return text, usage

    def _fit_large_input(self, text: str) -> str:
        """Shrink an input too large to send whole, and any oversized message left from a resumed session.
        Tells the user what happened and what it saves, before the request goes out."""
        window = self.context.context_window(self.settings.model)
        limit = large_input.inline_limit(window, int(getattr(self.settings, "large_input_tokens", 0) or 0))
        if limit is None:
            return text
        large_input.shrink_messages(self.conversation.messages, limit)
        fitted, path = large_input.fit(text, limit, upload=self.__dict__.get("_turn_from") == "user" and not self.is_subagent)
        full = large_input.estimate_tokens(text)
        if path is None and full < large_input.COST_NOTICE_TOKENS:
            return text
        sent = large_input.estimate_tokens(fitted)
        self._emit(LargeInputEvent(lines=text.count("\n") + 1, tokens_full=full, tokens_sent=sent, limit=limit,
                                   path=str(path or ""), spilled=path is not None, model=self.settings.model,
                                   cost_full=self._input_cost(full), cost_sent=self._input_cost(sent)))
        return fitted

    def _input_cost(self, tokens: int) -> float:
        try:
            from axon.providers.pricing import cost_for
            return float(cost_for(self.settings.model, Usage(input=tokens)))
        except Exception:
            return 0.0


    def _stop_result(self, text: str, reason: str, iterations: int, tool_calls: int, usage: Usage, error: str | None = None) -> TurnResult:
        self._phase = "idle"
        return TurnResult(final_text=text, stop_reason=reason, iterations=iterations, tool_calls_count=tool_calls, usage=usage, error=error)

    def _run_turn(self, user_input: str) -> TurnResult:
        total_usage = Usage()
        raw_prompt = user_input
        skills_run = self.__dict__.pop("_turn_skills", None)      # set by /skill-name for this turn
        # Only a turn the person started changes "what the person asked": a report or a scheduled prompt does not.
        self._turn_from = self.__dict__.pop("_turn_origin", "") or ("schedule" if self._model_written_prompt_flag() else "user")
        if self._turn_from == "user" and not self.is_subagent:
            self._auto_turns = 0
            self._note_user_request(raw_prompt)
        self.last_failed_turn = None
        self.budget_pause = None
        from axon.providers.task_budget import Tracker
        self._task_tracker = Tracker()
        ceiling = Decimal(str(self.settings.session_cost_ceiling or 0))
        if ceiling > 0 and budget_pause.session_spent(self) >= float(ceiling):
            spent_now = budget_pause.session_spent(self)
            if self.is_subagent:
                return self._stop_result(f"[Stopped: session budget reached (${spent_now:.2f} of ${float(ceiling):.2f}).]",
                                         "budget_exceeded", 0, 0, total_usage)
            msg = budget_pause.pause(self, setting="session_cost_ceiling", scope="session", spent=spent_now,
                                     limit=float(ceiling), prompt=raw_prompt, resume=False)
            self._emit(BudgetEvent(scope="session", action="paused", spent_usd=spent_now, projected_usd=0.0,
                                   limit_usd=float(ceiling), model=self.settings.model, message=msg))
            return self._stop_result("", "budget_exceeded", 0, 0, total_usage, error=msg)

        if not self.is_subagent:           # the project's daily and monthly budgets stop new turns like the session ceiling does
            try:
                from axon.features import cost_forecast as cf
                hit = cf.period_limit_hit(self.settings.workspace)
            except Exception:
                hit = None
            if hit:
                return self._stop_result(cf.limit_message(hit), "budget_exceeded", 0, 0, total_usage)

        compact_if_idle(self)          # off unless compact_idle_minutes is set

        self._hook_stop = ""
        self._declined = False
        if not self.is_subagent:
            import uuid
            self._prompt_id = str(uuid.uuid4())
            res = self._hook("UserPromptSubmit", {"prompt": user_input})
            if res is not None:
                title = str(getattr(res, "session_title", "") or "")
                if title:
                    try:
                        self.session.rename_session(title)
                    except Exception:
                        pass
                if res.blocked or getattr(res, "stop", False):
                    msg = res.message or getattr(res, "stop_reason", "") or "blocked"
                    tail = "" if getattr(res, "suppress_original_prompt", False) else f"\nOriginal prompt: {raw_prompt}"
                    return self._stop_result(f"Prompt blocked by UserPromptSubmit hook: {msg}{tail}", "blocked", 0, 0, total_usage)
                if res.additional_context:
                    user_input = f"{user_input}\n\n<user-prompt-submit-hook>\n{res.additional_context}\n</user-prompt-submit-hook>"

        typed: str | None = getattr(self, "_typed_text", None)
        if typed and not self.is_subagent and not self._model_written_prompt_flag():
            self._auto_memory_capture(typed)

        pending = self.take_pending_context()
        late = self._absorb_async_hooks()
        if late:
            pending = f"{pending}\n\n{late}" if pending else late
        if self._turn_from == "user" and not self.is_subagent:     # reports that came in meanwhile are read with it
            from axon.agent.state import agent_items_text
            waiting = getattr(self.message_queue, "take_agent_items", list)()
            if waiting:
                pending = "\n\n".join(t for t in (pending, agent_items_text(waiting)) if t)
        if pending:
            user_input = f"{pending}\n\n{user_input}" if user_input.strip() else pending
        self.conversation.repair()
        sid = str(getattr(self.session, "active_session_id", "") or "")        # uploads belong to this chat, whatever thread this is
        with storage.for_session(self.settings.workspace, sid):
            user_input = self._fit_large_input(user_input)
        # A subagent's prompt is written by the model: paths in it are files to read, not images to attach.
        # The same goes for a scheduled prompt.
        model_written = self.is_subagent or self.__dict__.pop("_model_written_prompt", False)
        from axon.tools.pdf_render import agent_vision
        with storage.for_session(self.settings.workspace, sid):
            self.conversation.append_user(user_input, attach_images=not model_written, vision=agent_vision(self))
        prompt_message = self.conversation.messages[-1]
        if skills_run:
            prompt_message["axon_skills"] = skills_run
        try:
            self.session.append_user(user_input, *([skills_run] if skills_run else []))
        except Exception:                   # not saved (another process has the session, a full disk): not sent either
            self._drop_from(prompt_message)
            raise
        if self._turn_from == "user" and not self.is_subagent:
            content = prompt_message.get("content")
            blocks = [b.get("text", "") for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            guide.sent(self, "\n".join([typed or "", user_input, *blocks]))
        self.message_queue.commit()
        self._current_turn_prompt = user_input
        self._give_saved_notes(prompt_message, typed or raw_prompt)

        total_tool_calls = 0
        final_text = ""
        iterations = 0
        stop_hook_forced = False
        stop_continuations = 0
        goal_round = 0                # grader calls so far this turn (the round limit is in agent.goal_rounds)
        last_round: list[dict[str, Any]] = []
        system_blocks = self.system_blocks()
        told_mode = self.settings.mode              # what the system prompt says about the permission mode
        tool_schemas = self.tool_schemas()
        limit = max(1, int(self.settings.max_iterations))
        auto_rounds = 0 if self.is_subagent else max(0, int(getattr(self.settings, "auto_continue", 0) or 0))
        auto_used = 0
        step_warned = False
        overflow_retries = 0
        unanswered_retries = 0        # requests sent again after a too-large error: they add nothing to the history
        output_continuations = 0
        self._stream_cuts = 0
        nudged = False                # the model was reminded once of a step it announced and did not take
        refusal_retried = False
        cut_text = ""                 # the part of the reply written before an output-limit cut
        guard = LoopGuard()

        while True:
            if iterations >= limit:
                if auto_used >= auto_rounds:        # Esc ends the turn by interrupt, so it never reaches here
                    break
                auto_used += 1                 # the step limit is a checkpoint, not a wall: keep going, say so
                limit += max(1, int(self.settings.max_iterations))
                step_warned = False
                self._emit(AutoContinueEvent(round=auto_used, max_rounds=auto_rounds,
                                             steps=max(1, int(self.settings.max_iterations)), total_steps=iterations))
                self.journal("auto_continue", {"round": auto_used, "max_rounds": auto_rounds, "iterations": iterations})
            if iterations > 0:
                if ceiling > 0 and budget_pause.session_spent(self) >= float(ceiling):
                    spent_now = budget_pause.session_spent(self)
                    if self.is_subagent:
                        return self._stop_result(
                            (final_text + "\n\n" if final_text else "") + f"[Stopped: session budget reached (${spent_now:.2f} of ${float(ceiling):.2f}).]",
                            "budget_exceeded", iterations, total_tool_calls, total_usage,
                        )
                    msg = budget_pause.pause(self, setting="session_cost_ceiling", scope="session", spent=spent_now,
                                             limit=float(ceiling), prompt=raw_prompt, resume=False)
                    budget_pause.finalize(self, prompt_message, raw_prompt)
                    self._emit(BudgetEvent(scope="session", action="paused", spent_usd=spent_now, projected_usd=0.0,
                                           limit_usd=float(ceiling), model=self.settings.model, message=msg))
                    return self._stop_result(final_text, "budget_exceeded", iterations, total_tool_calls, total_usage, error=msg)
                budget = int(self.settings.turn_token_budget or 0)
                if budget > 0 and (total_usage.input + total_usage.output) >= budget:
                    return self._stop_result(
                        (final_text + "\n\n" if final_text else "") + f"[Stopped: turn token budget of {budget:,} tokens reached.]",
                        "token_budget", iterations, total_tool_calls, total_usage,
                    )
                from axon.agent import client_budget as _cb      # task budget on providers without a native one
                _cb_line = _cb.exhausted(self)
                if _cb_line:
                    return self._stop_result((final_text + "\n\n" if final_text else "") + _cb_line,
                                             "token_budget", iterations, total_tool_calls, total_usage)
            iterations += 1

            try:   # exact prompt size (count-tokens endpoint) when the estimate is near the compact threshold; else a no-op
                self.context.exact.refine(self, system_blocks, tool_schemas, first_iteration=iterations == 1)
            except Exception:
                pass
            try:    # a background summary: swap it in, or start one near the threshold (between tool exchanges only)
                from axon.agent.compaction import background as _bg_compaction
                if _bg_compaction(self).step(system_blocks, tool_schemas):
                    system_blocks = self.system_blocks()
            except Exception as e:
                self.journal("error", {"error": f"background compaction failed: {type(e).__name__}: {e}"[:2000], "iteration": iterations})
            if self._refresh_recent_files():        # an edited file: its "current contents" block is out of date
                system_blocks = self.system_blocks()
            too_big = len(self.conversation.messages) > 4 and self.context.needs_compaction(
                self.conversation, system_blocks, tool_schemas, model=self.settings.model)
            covered = too_big and self._server_compaction_covers(system_blocks, tool_schemas)
            if too_big and not covered:
                if self._consecutive_compactions >= MAX_THRASH_COMPACTIONS:       # counted by compact()
                    self._consecutive_compactions = 0
                    return self._stop_result(
                        f"Context is still over the compaction threshold: the last {MAX_THRASH_COMPACTIONS} compactions freed too little. "
                        "Use /clear, or shrink large tool outputs or instruction files.",
                        "error", iterations, total_tool_calls, total_usage, error="compaction thrash",
                    )
                try:
                    if self.compact(trigger="auto"):
                        system_blocks = self.system_blocks()
                except Exception as e:
                    self.journal("error", {"error": f"auto-compaction failed: {type(e).__name__}: {e}"[:2000], "iteration": iterations})
            else:
                self._consecutive_compactions = 0
            stop = self._budget_guard(system_blocks, tool_schemas, iterations, total_tool_calls, total_usage, final_text)
            if stop is not None:
                budget_pause.finalize(self, prompt_message, raw_prompt)     # nothing answered yet: the prompt itself is what resumes
                return stop
            # The API is about to summarize: it must see the tool results, so nothing is trimmed or cleared before it does.
            self.context.prepare(self.conversation, system_blocks, tool_schemas, model=self.settings.model, rungs=0 if covered else 2)

            tokens_in = self.context.projected_tokens(self.conversation, system_blocks, tool_schemas)
            self._emit(
                    LLMCallStart(
                        iteration=iterations,
                        max_iterations=limit,           # grows with each automatic continuation
                        model=self.display_model(),
                        message_count=len(self.conversation.messages),
                        tokens_in=tokens_in,
                        tools_ingested=list(last_round),
                        user_prompt=user_input,
                        mode=self.settings.mode,
                    )
                )
            # The same context facts the live timeline shows, saved with this call's turn so a restored
            # session draws the step exactly as it was drawn live.
            self._think_blocks = []
            self._call_meta = {
                "message_count": len(self.conversation.messages),
                "tokens_in": tokens_in,
                "provider": self._provider_name(self.display_model()),
                "fed_back": [_fed_back_fact(t) for t in last_round],
                # what the model chose from: the tool definitions sent with this call
                "tool_count": len(tool_schemas),
                "prompt_tools": self._prompt_tools_active(),
            }

            try:
                fingerprint = self._cache.fingerprint(self.settings.model, str(self.settings.effort), system_blocks, tool_schemas, self.conversation.messages)
            except Exception:
                fingerprint = None
            context_tokens = self.context.projected_tokens(self.conversation, system_blocks, tool_schemas)
            speak = "" if self.is_subagent else follow_up.speak_between(raw_prompt, iterations == 1)
            unsay = self._merge_user_note(speak) if speak else None      # for this request only: it is not part of the chat
            try:
                turn, outcome, err = self._call_model(system_blocks, tool_schemas, iterations)
            finally:
                if unsay is not None:
                    unsay()
            if turn is not None:
                total_usage = total_usage + turn.usage
                try:
                    self._task_tracker.add(turn.usage, inclusive=getattr(self.provider, "name", "") == "openai_compat")
                except Exception:
                    pass
            cost, call_model = self._record_call(turn, outcome, err, iterations, fingerprint, context_tokens)
            total_usage = total_usage + self._last_cut_usage
            t0, t1 = self._last_call_window

            if outcome == "steered":
                if self._steer_interrupt(turn, call_model, cost, t0, t1, iterations):
                    continue
                outcome = "ok"      # the message was taken meanwhile: go on with what streamed

            if outcome == "error" and overflow_retries < MAX_OVERFLOW_RETRIES and large_input.is_context_overflow(err):
                overflow_retries += 1
                if self._recover_from_overflow(overflow_retries):
                    unanswered_retries += 1
                    system_blocks = self.system_blocks()
                    continue

            if outcome == "error" and not refusal_retried and not self.is_subagent:
                from axon.agent import refusal as _refusal
                if _refusal.is_filter_error(err):
                    refusal_retried = True        # a content-filter error is a refusal: one retry on the fallback model
                    notice = _refusal.retry(self, None, reason="content filter")
                    if notice:
                        from axon.providers.base import retry_event as _retry_event
                        self._emit(_retry_event(1, 1, 0.0, notice))
                        system_blocks = self.system_blocks()
                        tool_schemas = self.tool_schemas()
                        continue

            if outcome == "error":
                from axon.agent import limit_wait
                if limit_wait.offer(self, err):
                    unanswered_retries += 1
                    continue
                msg = f"Provider error: {err}"
                # Only a request re-sent after a refused (too large) one adds nothing to the history. An overflow
                # that could not be recovered, or one that cut a reply short, is not such a retry.
                untouched = iterations - unanswered_retries <= 1
                if untouched:
                    # Nothing happened this turn: roll the prompt back so the next request stays valid.
                    self._drop_from(prompt_message)
                    hint = "Your message was not answered and is not in the history; /retry sends it again."
                else:
                    # Tool calls and results of this turn stay in the history, so the model can pick up
                    # exactly where the failed request left off.
                    ran = f" ({total_tool_calls} tool call(s) already ran)" if total_tool_calls else ""
                    hint = f"Progress from this turn is kept{ran}; type 'continue' or /retry to resume."
                self.last_failed_turn = {"prompt": raw_prompt, "resume": not untouched}
                self.journal("error", {"error": f"{type(err).__name__}: {err}"[:2000], "iteration": iterations,
                                       "model": call_model, "tool_calls_so_far": total_tool_calls})
                try:
                    # A typed record (not a fake assistant message): resume replays the history without the
                    # unanswered prompt, and /retry in a resumed session can resend it.
                    self.session.append("turn_failed", {"prompt": raw_prompt, "resume": not untouched,
                                                        "rolled_back": untouched, "error": msg[:4000],
                                                        "tool_calls": total_tool_calls})
                except Exception:
                    pass
                return self._stop_result(f"{msg}\n  {hint}", "error", iterations, total_tool_calls, total_usage,
                                         error=f"{err}\n  {hint}")

            assert turn is not None
            if turn.stop_reason == "compaction":
                # Server-side compaction paused the reply: the summary block goes first, the newest turns follow it
                # word for word, and the same request is made again (nothing of this reply is an answer).
                from axon.agent.compaction import apply_server_compaction
                apply_server_compaction(self, turn, call_model, cost)
                system_blocks = self.system_blocks()
                continue
            self.conversation.append_assistant(turn)
            try:
                self.session.append_turn(turn, model=call_model, cost=cost, duration_s=max(0.0, t1 - t0),
                                         call=self._call_meta, thinking_s=list(self._think_blocks))
            except TypeError:
                self.session.append_turn(turn)
            silent = outcome == "ok" and self._reply_silent
            if silent and cut_text:
                final_text = cut_text                    # the words said earlier are the answer, not the note about the silence
            else:
                final_text = cut_text + turn.text        # a reply continued after the output limit is one answer

            if outcome == "interrupted":
                return self._stop_result(final_text or INTERRUPTED_NOTE, "interrupted", iterations, total_tool_calls, total_usage)

            tool_uses = turn.tool_uses
            if tool_uses:
                cut_text = ""
            if not tool_uses and turn.stop_reason == "refusal" and not refusal_retried and not self.is_subagent:
                from axon.agent import refusal as _refusal
                refusal_retried = True            # one retry per turn, never a loop
                notice = _refusal.retry(self, turn)
                if notice:
                    from axon.providers.base import retry_event as _retry_event
                    self._emit(_retry_event(1, 1, 0.0, notice))
                    system_blocks = self.system_blocks()
                    tool_schemas = self.tool_schemas()
                    continue
            if (not tool_uses and turn.stop_reason == "model_context_window_exceeded"
                    and overflow_retries < MAX_OVERFLOW_RETRIES):
                overflow_retries += 1
                self._recover_from_overflow(overflow_retries)
                follow = "[The context filled up during your reply, so older content was shortened. Continue from where you stopped.]"
                self.conversation.append_user(follow)
                self.session.append_user(follow)
                system_blocks = self.system_blocks()
                continue
            follow = ""
            if tool_uses:
                pass
            elif outcome == "cut":
                follow, cut_text = follow_up.CONTINUE_AFTER_CUT, final_text
            elif turn.stop_reason == "max_tokens" and output_continuations < (1 if silent else MAX_OUTPUT_CONTINUATIONS):
                # The reply was cut by the output limit, not finished: pick up where it stopped.
                output_continuations += 1
                if silent:
                    follow = follow_up.ANSWER_NOW
                else:
                    follow, cut_text = follow_up.CONTINUE_AFTER_LIMIT, final_text
            elif (turn.stop_reason == "end_turn" and not nudged and tool_schemas and self.settings.mode != "plan"
                  and getattr(self, "_axon_panel", None) is None     # Axon in Chrome has its own, better reminder
                  and follow_up.announces_a_step(turn.text)):
                nudged = True
                self._note_retry(1, 1, 0.0, "the model announced a step and stopped; reminded it to take it", iterations)
                follow, cut_text = follow_up.DO_IT_NOW, final_text + "\n\n"
            if follow:
                self.conversation.append_user(follow)
                self.session.append_user(follow)
                continue
            if silent and not cut_text:
                self._emit(TextDelta(text=final_text))       # Axon's own words were not streamed: show them like an answer
            if not tool_uses:
                event = "SubagentStop" if self.is_subagent else "Stop"
                res = self._hook(event, {"stop_hook_active": stop_hook_forced, "last_assistant_message": final_text})
                feedback = ""
                if res is not None and not getattr(res, "stop", False):
                    if res.blocked and res.message:
                        feedback = res.message
                    elif res.additional_context:
                        feedback = res.additional_context
                if feedback and stop_continuations < _stop_hook_cap():
                    stop_hook_forced = True
                    stop_continuations += 1
                    follow = f"[{event} hook feedback] {feedback}"
                    self.conversation.append_user(follow)
                    self.session.append_user(follow)
                    continue
                goal = "" if self.is_subagent else self.active_goal
                if goal and turn.stop_reason not in ("max_tokens", "refusal") and str(final_text).strip():
                    # Done-when goal: an independent grader checks the answer against objective evidence (agent/goal.py).
                    from axon.agent import goal as goal_mod
                    decision = goal_mod.check_after_answer(self, goal, raw_prompt, final_text, goal_round, iterations, limit)
                    if decision.graded:
                        goal_round += 1
                    if decision.stop:
                        return self._stop_result(final_text, "interrupted", iterations, total_tool_calls, total_usage)
                    if decision.follow_up:
                        self.conversation.append_user(decision.follow_up)
                        self.session.append_user(decision.follow_up)
                        continue
                return self._stop_result(final_text, turn.stop_reason, iterations, total_tool_calls, total_usage)

            total_tool_calls += len(tool_uses)
            try:
                self._rationales = tool_rationales(turn, self.registry, self._prev_round_tools)
                for tu_id, (why, source) in self._rationales.items():
                    name = next((t.name for t in tool_uses if t.id == tu_id), "")
                    self._emit(ToolRationale(id=tu_id, name=name, text=why, source=source))
            except Exception:
                self._rationales = {}
            self._prev_round_tools = list(tool_uses)
            cut_by = turn.stop_reason if turn.stop_reason in ("max_tokens", "model_context_window_exceeded") else ""
            if cut_by:
                why = ("Not executed: the response hit the max_tokens limit while writing this tool call, so its "
                       "arguments may be truncated. Retry with smaller steps (e.g. write large files in parts)."
                       if cut_by == "max_tokens" else
                       "Not executed: the context window filled while this tool call was being written, so its arguments "
                       "may be truncated. Older content has been shortened to make room; make the call again.")
                results = [ToolResultBlock(tool_use_id=tu.id, content=why, is_error=True) for tu in tool_uses]
            else:
                try:
                    results = self._execute_batch(tool_uses)
                except KeyboardInterrupt:
                    partial = list(self._partial_results) if len(self._partial_results) == len(tool_uses) else [None] * len(tool_uses)
                    results = [
                        r if r is not None else ToolResultBlock(tool_use_id=tu.id, content="Interrupted by user before completion.", is_error=True)
                        for r, tu in zip(partial, tool_uses)
                    ]
                    self.conversation.append_tool_results(results, provider_encoder=self._encoder())
                    self._append_results(results)
                    raise
                except Exception as e:
                    results = [
                        ToolResultBlock(tool_use_id=tu.id, content=f"Tool execution failed unexpectedly: {type(e).__name__}: {e}", is_error=True)
                        for tu in tool_uses
                    ]

            guide.note(self, mid_turn=True)
            batch_stop = self._hook_stop
            if not cut_by:          # nothing ran, so there is no batch to report
                calls = []
                for tu, r in zip(tool_uses, results):
                    calls.append({"tool_name": tu.name, "tool_input": tu.input if isinstance(tu.input, dict) else {},
                                  "tool_use_id": tu.id, "tool_response": untrusted.unwrap(str(r.content))[:20_000]})
                batch = self._hook("PostToolBatch", {"tool_calls": calls, "errors": sum(1 for r in results if r.is_error)})
                if batch is not None:
                    if batch.additional_context:
                        results = self._with_note(results, f"<system-reminder>\n{batch.additional_context}\n</system-reminder>")
                    if batch.blocked or getattr(batch, "stop", False):
                        batch_stop = batch_stop or batch.message or getattr(batch, "stop_reason", "") or "Stopped by PostToolBatch hook"
            repeated, times = ("", 0) if cut_by else guard.note(
                (tu.name, tu.input, untrusted.unwrap(str(r.content)), bool(r.is_error)) for tu, r in zip(tool_uses, results))
            if WARN_AT <= times < STOP_AT:
                results = self._with_note(results, LOOP_NOTE.format(n=times, tool=repeated, stop=STOP_AT))
            late = self._absorb_async_hooks()
            if late:
                results = self._with_note(results, late)
            if self._steer_pending():        # the user has just said something: that is news, not a loop
                guard, times = LoopGuard(), 0
            results = self._deliver_steer(results, iterations)
            left = limit - iterations
            if not step_warned and 0 < left <= STEP_WARNING_LEFT and auto_used >= auto_rounds:   # only before the real stop
                step_warned = True
                warning = STEP_WARNING_SUB if self.is_subagent else STEP_WARNING_MAIN
                results = self._with_note(results, warning.format(left=left, s="" if left == 1 else "s", limit=limit))
                self.journal("step_warning", {"left": left, "limit": limit, "iteration": iterations})
            self.conversation.append_tool_results(results, provider_encoder=self._encoder())
            self._append_results(results)
            self.message_queue.commit()
            last_round = self._observations(tool_uses, results, iterations)
            stop_continuations = 0
            if self.settings.mode != told_mode:     # a plan was approved, or the user switched the mode meanwhile
                told_mode = self.settings.mode
                system_blocks = self.system_blocks()
            if cut_by == "model_context_window_exceeded" and overflow_retries < MAX_OVERFLOW_RETRIES:
                # Same recovery as a text reply cut by a full context: without it the next call overflows again.
                overflow_retries += 1
                self._recover_from_overflow(overflow_retries)
                system_blocks = self.system_blocks()
            if batch_stop:
                self._hook_stop = ""
                return self._stop_result((final_text + "\n\n" if final_text else "") + f"[Stopped by hook: {batch_stop}]",
                                         "blocked", iterations, total_tool_calls, total_usage)
            if self._declined:
                self._declined = False
                return self._stop_result(final_text, "declined", iterations, total_tool_calls, total_usage)
            if times >= STOP_AT:
                self.journal("loop_stopped", {"tool": repeated, "times": times, "iterations": iterations})
                why = f"[Axon stopped: the same {repeated} call was made {times} times in a row with the same result.]"
                if self.is_subagent:         # its report is all the lead gets
                    report, wrap_usage = self._step_limit_wrap_up(system_blocks, tool_schemas, iterations, last_round, user_input,
                                                                  note=LOOP_WRAP_UP_NOTE.format(tool=repeated, times=times))
                    total_usage = total_usage + wrap_usage
                    return self._stop_result(f"{why}\n\n{report or final_text}".strip(), "loop", iterations, total_tool_calls, total_usage)
                return self._stop_result((final_text + "\n\n" if final_text else "") + why + " Say what to try instead, or type continue.",
                                         "loop", iterations, total_tool_calls, total_usage)
            if self._auto_blocked:
                why, self._auto_blocked = self._auto_blocked, ""
                return self._stop_result((final_text + "\n\n" if final_text else "") + f"[Axon stopped: {why}]",
                                         "blocked", iterations, total_tool_calls, total_usage)

        budget = int(self.settings.turn_token_budget or 0)
        over_budget = (ceiling > 0 and budget_pause.session_spent(self) >= float(ceiling)) or (
            budget > 0 and (total_usage.input + total_usage.output) >= budget)
        # Subagents only: their report is all the delegating agent gets. The main agent keeps exactly
        # max_iterations calls (--max-turns N means N); the user sees its work and can say "continue".
        if self.is_subagent and not over_budget:
            report, wrap_usage = self._step_limit_wrap_up(system_blocks, tool_schemas, iterations, last_round, user_input)
            total_usage = total_usage + wrap_usage
            if report:
                return self._stop_result(report, "max_iterations", iterations, total_tool_calls, total_usage)
        hint = ""
        if not self.is_subagent:
            # The work so far is in the history: /retry (or "continue") resumes this turn from there, instead of
            # starting over and losing the context of what was already done.
            self.last_failed_turn = {"prompt": raw_prompt, "resume": True}
            try:
                self.session.append("turn_failed", {"prompt": raw_prompt, "resume": True, "rolled_back": False,
                                                    "error": f"max_iterations={self.settings.max_iterations}",
                                                    "tool_calls": total_tool_calls})
            except Exception:
                pass
            hint = " Type continue (or /retry) to resume it."
            if getattr(self.settings, "session_cost_ceiling", 0):
                hint += " If the session budget stops it, run /budget raise <usd> or /budget off first."
        return self._stop_result(
            (final_text + "\n\n" if final_text else "")
            + (f"[Axon reached the maximum iteration ceiling ({self.settings.max_iterations} iterations) without concluding.{hint}]"
               if not auto_used else
               f"[Axon reached the maximum iteration ceiling: {iterations} steps ({self.settings.max_iterations} and "
               f"{auto_used} automatic continuation{'s' if auto_used != 1 else ''}) without concluding.{hint}]"),
            "max_iterations", iterations, total_tool_calls, total_usage,
        )

    def _append_results(self, results: list[ToolResultBlock]) -> None:
        timings = {r.tool_use_id: self._tool_timings.pop(r.tool_use_id) for r in results if r.tool_use_id in self._tool_timings}
        full = getattr(self, "_full_outputs", None) or {}
        full = {r.tool_use_id: full[r.tool_use_id] for r in results if r.tool_use_id in full}
        try:
            if full:
                self.session.append_results(results, timings=timings, full_outputs=full)
            else:
                self.session.append_results(results, timings=timings)
        except TypeError:
            self.session.append_results(results)

    def _log_usage(self, model: str, usage: Usage, cost: float, source: str, duration_s: float | None = None) -> None:
        """Append every LLM call to the global usage log (~/.axon/usage.jsonl)."""
        try:
            from axon import storage
            storage.record_usage(
                workspace=self.settings.workspace,
                session_id=str(getattr(self.session, "active_session_id", "") or ""),
                model=model,
                source=source,
                usage={"input": int(usage.input or 0), "output": int(usage.output or 0),
                       "cache_read": int(usage.cache_read or 0), "cache_write": int(usage.cache_write or 0),
                       "reasoning": int(getattr(usage, "reasoning", 0) or 0)},
                cost=float(cost or 0.0),
                duration_s=round(duration_s, 3) if duration_s is not None else None,
            )
        except Exception:
            pass

    def _cache_status(self, fingerprint: dict[str, Any], usage: Usage, iteration: int, context_tokens: int,
                      diagnostics: Any = None) -> CacheStatus | None:
        try:
            from axon.features.insights import api_cause
            miss, cause = self._cache.observe(fingerprint, usage, str(getattr(self.provider, "name", "")))
            inp = int(usage.input or 0)
            read = int(usage.cache_read or 0)
            resent, source = 0, ""
            if miss and self._cache.last_prev_read > 0:
                resent, source = max(0, self._cache.last_prev_read - read), "local"
            api = api_cause(diagnostics)
            if api is not None and (api[1] > 0 or miss):    # the API's own answer wins over the local comparison
                miss, cause, source = True, api[0], "api"
                if api[1] > 0:
                    resent = api[1]
            window = self.context.context_window(self.settings.model)
            return CacheStatus(
                iteration=iteration,
                input_tokens=inp,
                cached_tokens=read,
                cache_write_tokens=int(usage.cache_write or 0),
                hit_pct=round(100.0 * read / inp, 1) if inp else 0.0,
                miss=miss,
                cause=cause,
                context_tokens=context_tokens,
                context_window=window,
                context_pct=round(100.0 * context_tokens / window, 1) if window else 0.0,
                resent_tokens=resent,
                source=source if miss else "",
            )
        except Exception:
            return None

    def _annotate_manifest(self, cost: float, status: CacheStatus | None, model: str, turn: AssistantTurn | None) -> None:
        """Attach the cost and the cache verdict to the prompt manifest of this call (read by /ctxdiff)."""
        try:
            if turn is None or not self._cache.manifests:
                return
            m = self._cache.manifests[-1]
            m["cost"] = float(cost)
            if status is not None:
                from axon.features.insights import extra_cost
                m.update(miss=status.miss, cause=status.cause, resent=status.resent_tokens,
                         extra_cost=extra_cost(model, status.resent_tokens, turn.usage) if status.miss else None)
        except Exception:
            pass

    @staticmethod
    def _cache_detail(model: str, turn: AssistantTurn | None, status: CacheStatus | None) -> str:
        """` · 41k tokens re-sent · +$0.11` for a cache miss whose size is known; empty otherwise."""
        if turn is None or status is None or not status.miss or status.resent_tokens <= 0:
            return ""
        try:
            from axon.features.insights import extra_cost, miss_detail
            return miss_detail(status.resent_tokens, extra_cost(model, status.resent_tokens, turn.usage))
        except Exception:
            return ""

    def _projected_request_cost(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]]) -> float:
        tokens = self.context.projected_tokens(self.conversation, system_blocks, tool_schemas)
        try:
            from axon.providers.pricing import cost_for
            return float(cost_for(self.settings.model, Usage(input=tokens, output=min(2048, self._max_output_tokens()))))
        except Exception:
            return 0.0

    def _budget_guard(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]], iterations: int,
                      tool_calls: int, usage: Usage, final_text: str) -> TurnResult | None:
        """Live budget guard: project the next request's cost and warn / stop / downgrade before sending."""
        turn_limit = getattr(self.settings, "budget_turn_usd", None)
        sess_limit = getattr(self.settings, "budget_session_usd", None)
        period: list[tuple[str, float, float]] = []
        if not self.is_subagent:
            try:
                from axon.features import cost_forecast as cf
                st = cf.budget_status(self.settings.workspace)
                period = [(k, st[k]["spent"] + budget_pause.running_spend(self), st[k]["limit"]) for k in cf.SCOPES if st.get(k)]
            except Exception:
                period = []
        if not turn_limit and not sess_limit and not period:
            return None
        projected = self._projected_request_cost(system_blocks, tool_schemas)
        spent_turn = budget_pause.turn_spent(self)         # running subagents count toward every cap
        spent_sess = budget_pause.session_spent(self)
        checks = [("turn", spent_turn, turn_limit), ("session", spent_sess, sess_limit), *period]
        for scope, spent, limit in checks:
            if not limit or spent + projected <= float(limit):
                continue
            action = str(getattr(self.settings, "budget_action", "stop"))
            small = self.settings.small_model
            if action == "downgrade" and small and small != self.settings.model:
                old = self.settings.model
                from axon.providers.registry import settings_for_model
                self.settings = settings_for_model(small, self.settings).model_copy(update={"model": small})
                if type(self.provider).__module__.startswith("axon.providers"):
                    try:
                        self.provider = make_provider(small, self.settings, role="main")
                    except Exception:
                        pass
                self._emit(BudgetEvent(scope=scope, action="downgrade", spent_usd=spent, projected_usd=projected,
                                       limit_usd=float(limit), model=old, new_model=small,
                                       message=f"Switched to {small} to stay within the {scope} budget."))
                return None
            if action == "warn":
                key = f"{scope}:{self._turn_counter}"
                if key not in self._budget_warned:
                    self._budget_warned.add(key)
                    self._emit(BudgetEvent(scope=scope, action="warn", spent_usd=spent, projected_usd=projected,
                                           limit_usd=float(limit), model=self.settings.model,
                                           message=f"The next request would exceed the {scope} budget."))
                return None
            if scope in ("turn", "session") and not self.is_subagent:
                msg = budget_pause.pause(self, setting="budget_turn_usd" if scope == "turn" else "budget_session_usd",
                                         scope=scope, spent=spent, limit=float(limit), prompt="", resume=False)
                self._emit(BudgetEvent(scope=scope, action="paused", spent_usd=spent, projected_usd=projected,
                                       limit_usd=float(limit), model=self.settings.model, message=msg))
                return self._stop_result(final_text, "budget_exceeded", iterations, tool_calls, usage, error=msg)
            msg = (f"[Stopped by budget guard: {scope} spend ${spent:.4f} + next request ~${projected:.4f} "
                   f"would exceed the ${float(limit):.2f} {scope} budget.]")
            self._emit(BudgetEvent(scope=scope, action="stop", spent_usd=spent, projected_usd=projected,
                                   limit_usd=float(limit), model=self.settings.model, message=msg))
            return self._stop_result((final_text + "\n\n" if final_text else "") + msg, "budget_exceeded", iterations, tool_calls, usage)
        return None


    _FULL_OUTPUT_RE = re.compile(r"\(full output, [\d,]+ chars, saved to (.+?\.txt)\)")   # a folder name may hold ")"


    def _model_written_prompt_flag(self) -> bool:
        return bool(self.__dict__.get("_model_written_prompt", False))

    def _give_saved_notes(self, message: dict[str, Any], query: str) -> None:
        """Saved facts that fit this message go to the model with it; facts deleted since are taken out (axon.memory.chat)."""
        if self.is_subagent:
            return
        try:
            from axon.memory import chat
            for text in chat.give(self, message, query):
                self._emit(MemoryLoadedEvent(path="", reason="saved", message=text))
        except Exception as e:                       # the turn goes on without saved notes
            _log.debug("saved notes were not added: %s", e)

    def _auto_memory_capture(self, text: str) -> None:
        """Save durable facts the user just stated to this project's auto memory (regex only: no model call, no wait)."""
        try:
            from axon.agent import auto_memory as am
            from axon.features import memory_history as _mh
            with _mh.writing_as("auto-capture", str(getattr(self.session, "active_session_id", "") or "")):
                facts = am.capture(self.settings.workspace, text, self.settings)
            if facts:
                self._emit(MemoryLoadedEvent(path=str(am.mf.scope_dir(self.settings.workspace, "project")), reason="saved",
                                             message=am.saved_notice(facts)))
        except Exception:
            pass


