"""
Type-ahead while the agent works.

InFlightInputListener reads keys in a background thread during a turn (POSIX termios and
Windows consoles via axon.platform). The prompt under the turn is the waiting prompt itself: the same
editor, keys, menus of /commands and @files, pasted-text chips and history (input.PromptEditor), drawn
by the pinned footer. Enter queues what was typed marked ``steer=True``: the agent loop hands steer
messages to the model between tool rounds ("[User added while you were working]: ..."), and whatever is
left runs as the next prompt. A command, a ! line or a # note waits for the end of the turn; /btw runs a
side question, /q edits the queue, read-only commands (/cost, /context, /status, /tasks ...) answer at
once. Up on an empty prompt pulls the last queued message back for editing. Ctrl+X Ctrl+S (or
Ctrl+Enter) queues the draft and interrupts the turn so the queue runs now. Ctrl+X Ctrl+K stops all
background subagents (press twice within 3 s). Shift+Tab changes the permission mode. Esc on an empty
prompt interrupts the running turn, like Ctrl+C.

`paused()` temporarily stops any active listener and restores normal terminal mode so that
approval prompts, pickers or editors can read stdin; the listener resumes afterwards.
"""
from __future__ import annotations

import _thread
import contextlib
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from axon import platform as plat
from axon.ui import input as prompt
from axon.ui.theme import BOLD, CYAN, GOLD, MINT, ROSE, RST, SLATE, WHITE

if TYPE_CHECKING:
    from axon.agent.loop import Agent

_HAS_TERMIOS = plat.HAS_TERMIOS  # back-compat flag

_active_lock = threading.Lock()
_active: list["InFlightInputListener"] = []


def _output_lock() -> Any:
    try:
        from axon.ui.theme import OUTPUT_LOCK
        return OUTPUT_LOCK
    except (ImportError, AttributeError):
        return _LOCAL_LOCK


_LOCAL_LOCK = threading.RLock()
MODE_SETTLES_S = 0.7      # after Shift+Tab: a mode that is only passed on the way to another one never applies


def _say(text: str) -> None:
    """Write a status line from the listener thread without interleaving with the renderer."""
    with _output_lock():
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except Exception:
            pass


@contextlib.contextmanager
def paused() -> Iterator[None]:
    """Pause every active listener (terminal back in cooked mode) for the duration."""
    from axon.ui import screen_log
    with _active_lock:
        listeners = list(_active)
    for listener in listeners:
        listener.pause()
    tag = screen_log.current_tag
    screen_log.set_tag(None)         # a question is not part of the block the renderer was printing
    try:
        yield
    finally:
        screen_log.set_tag(tag)
        for listener in listeners:
            listener.resume()


def push_queued(queue: Any, text: str, steer: bool = False, **kw: Any) -> Any:
    """Push onto agent.message_queue, flagging ``steer`` (uses the queue's own flag when its
    ``push`` accepts one, else sets the attribute on the returned item)."""
    try:
        item = queue.push(text, steer=steer, **kw)
    except TypeError:
        item = queue.push(text)
    try:
        if getattr(item, "steer", None) != steer:
            setattr(item, "steer", steer)
    except (AttributeError, TypeError):
        pass
    return item


# Read-only commands that answer immediately while a turn runs (everything else is queued).
INSTANT_COMMANDS = frozenset({"cost", "usage", "ledger", "context", "tokens", "status", "help", "tasks", "tell", "msg", "list-agents", "peers", "agent", "peer", "stop",
                              "kb", "keybindings", "shortcuts"})

def is_instant_command(line: str) -> bool:
    """True for a read-only built-in that may run beside the turn (``/context limit ...`` changes
    settings, so it still waits in the queue)."""
    words = line.split()
    if not words or not words[0].startswith("/"):
        return False
    name = words[0][1:].lower()
    if name not in INSTANT_COMMANDS:
        return False
    return not (name in ("context", "tokens") and len(words) > 1 and words[1].lower() in ("limit", "size", "window"))


_type_ahead: list[str] = []
_type_ahead_lock = threading.Lock()


def _stash_type_ahead(text: str) -> None:
    with _type_ahead_lock:
        _type_ahead.append(text)


def take_type_ahead() -> str:
    """Unsent draft typed during the last turn (handed to the next prompt as its initial text)."""
    with _type_ahead_lock:
        text = "".join(_type_ahead)
        _type_ahead.clear()
    return text


def _record_btw(agent: Any, question: str, answer: str, error: str = "") -> None:
    """Keep mid-turn /btw questions and answers (journal + transcript)."""
    try:
        from axon.session.activity import record_side_question
        record_side_question(agent, question, answer, error=error, source="btw-in-flight")
    except Exception:
        pass


class TurnEditor(prompt.PromptEditor):
    """The prompt's editor under a running turn. What a key means only there comes back as ("turn", listener method)."""

    _NOW = {"chat:sendNow": "_send_now", "chat:queueSubmit": "_submit", "chat:killAgents": "_stop_background_agents",
            "chat:interrupt": "_interrupt_turn", "chat:cycleMode": "_cycle_mode", "app:todos": "_toggle_tasks",
            "app:suspend": "_suspend_turn"}
    _HISTORY = ("cursor:up", "cursor:down", "history:prev", "history:next", "history:search")

    def do(self, action: str) -> tuple[str, Any] | None:
        st = self.st
        if action in self._NOW:
            return ("turn", self._NOW[action])
        if action == "chat:cancel":
            if st.popup() is not None:
                st.dismissed = True
            elif st.buf:
                st.clear()
                st.notice = "draft cleared · ↑ to restore · esc again stops the turn"
            else:
                return ("turn", "_interrupt_turn")
            return None
        if action == "chat:exit":               # ctrl+d deletes here; it never ends a session that is working
            st.delete()
            return None
        if action == "cursor:left" and not st.buf:
            return None
        if action == "cursor:up" and not st.buf:
            return ("turn", "_recall")
        if action in self._HISTORY and not st.history:
            st.history, st.history_pastes = prompt.history_entries(cwd=str(st.cwd))
        return super().do(action)


class InFlightInputListener:
    """Context manager running the background key listener for one agent turn."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self._stop_event = threading.Event()
        self._pause_count = 0
        self._pause_lock = threading.Lock()
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._idle_event = threading.Event()
        self._thread: threading.Thread | None = None
        settings = getattr(agent, "settings", None)
        self._ed = prompt.new_editor(agent, Path(getattr(settings, "workspace", None) or Path.cwd()), str(getattr(settings, "mode", "") or ""))
        self._editor = TurnEditor(self._ed)
        # Held for the length of one key and of one drawing. Whoever holds it must not print or wait for OUTPUT_LOCK:
        # the footer draws the prompt while it holds that one.
        self._lock = threading.Lock()
        self._mode_due = 0.0            # when the mode chosen with Shift+Tab applies (0: it is the turn's own)
        self._kill_armed = 0.0
        self._suspend = False           # Ctrl+Z was pressed
        self._interrupting = False      # "Interrupting…" was printed for this turn
        self._footer: Any = None

    # Draft accessors (kept for callers/tests that used the old list buffer).
    @property
    def _buffer(self) -> list[str]:
        return list(self._ed.buf)

    @_buffer.setter
    def _buffer(self, value: list[str]) -> None:
        self._ed.set_text("".join(value))

    @property
    def _cursor_pos(self) -> int:
        return self._ed.pos

    @_cursor_pos.setter
    def _cursor_pos(self, value: int) -> None:
        self._ed.pos = max(0, min(int(value), len(self._ed.buf)))

    def draft(self) -> str:
        """Current type-ahead draft (shown on the spinner line)."""
        return self._ed.buf

    # ── lifecycle ──────────────────────────────────────────────────────────
    def __enter__(self) -> InFlightInputListener:
        self._stop_event.clear()
        self._interrupting = False
        if not plat.is_interactive():
            return self
        with _active_lock:
            _active.append(self)
        from axon.ui import footer as _footer
        from axon.ui.fullscreen import footer_class
        in_screen = footer_class()       # full-screen mode: the footer is the panel at the bottom
        if in_screen is not None or _footer.enabled():
            try:
                self._attach((in_screen or _footer.PinnedFooter)(self.agent, self.draft))
                self._footer.start()
            except Exception:
                self._footer = None
        try:
            from axon.ui.render import Renderer, Spinner
            Renderer.interrupt_hint = "esc to interrupt"
            if self._footer is None:     # the pinned box shows the draft; otherwise it rides the spinner line
                Spinner.draft_provider = self.draft
        except (ImportError, AttributeError):
            pass
        self._thread = threading.Thread(target=self._run, daemon=True, name="InFlightInputListener")
        self._thread.start()
        return self

    def _attach(self, footer: Any) -> None:
        """*footer* draws this prompt and passes the clicks on it on."""
        footer.on_edit, footer.on_click, footer.on_drag, footer.frame = self._edit_queued, self._click, self._drag, self._frame
        self._footer = footer

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        was_listening = self._thread is not None
        self._stop_event.set()
        self._resume_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if self._footer is not None:
            self._footer.stop()
            self._footer = None
        with _active_lock:
            if self in _active:
                _active.remove(self)
        self._thread = None
        self._settle_mode(at_once=True)
        try:
            from axon.ui.render import Spinner
            if getattr(Spinner, "draft_provider", None) == self.draft:
                Spinner.draft_provider = None
        except (ImportError, AttributeError):
            pass
        with self._lock:
            leftover, pos, pastes = self._ed.buf, self._ed.pos, self._ed.pastes
            self._ed.set_text("")
        if leftover.strip() and was_listening:
            if prompt.PASTE_CHIP_RE.search(leftover) and prompt._RESIZE_DRAFT is None:
                prompt._RESIZE_DRAFT = (leftover, pos, dict(pastes))      # the chips still stand for what was pasted
            else:
                _stash_type_ahead(leftover)

    def pause(self, timeout: float = 1.0) -> None:
        """Stop reading and leave raw mode (blocks until the thread is idle)."""
        with self._pause_lock:
            self._pause_count += 1
            self._resume_event.clear()
        if self._footer is not None:
            self._footer.suspend()
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._idle_event.wait(timeout)

    def resume(self) -> None:
        with self._pause_lock:
            self._pause_count = max(0, self._pause_count - 1)
            if self._pause_count == 0:
                self._idle_event.clear()
                self._resume_event.set()
                if self._footer is not None:
                    self._footer.resume()

    @property
    def is_paused(self) -> bool:
        return self._pause_count > 0

    def _run(self) -> None:
        while not self._stop_event.is_set():
            if self.is_paused:
                self._idle_event.set()
                self._resume_event.wait(0.2)
                continue
            self._idle_event.clear()
            try:
                with plat.raw_terminal(isig=False):
                    while not self._stop_event.is_set() and not self.is_paused and not self._suspend:
                        key = plat.read_key(timeout=0.05, report_resize=False)
                        if key:
                            self._handle_key_safely(key)
                        self._settle_mode()
                if self._suspend:
                    self._suspend = False
                    self._stop_process()
            except EOFError:
                break
            except Exception:
                break
        self._idle_event.set()

    def _stop_process(self) -> None:
        """Ctrl+Z: back to the shell in the middle of a turn; ``fg`` draws the live rows again and the turn goes on."""
        from axon.ui.render import pause_spinners
        with pause_spinners(), _output_lock():
            if self._footer is not None:
                self._footer.suspend()
            sys.stdout.write("\n  [Axon suspended: run `fg` to come back. The turn waits.]\n")
            sys.stdout.flush()
            os.kill(os.getpid(), signal.SIGTSTP)        # returns after `fg`
            if self._footer is not None:
                self._footer.resume()

    # ── key handling (public for tests) ────────────────────────────────────
    def _handle_key_safely(self, key: str) -> None:
        """A key whose handling fails must not end the listener: Esc would stop working for the rest
        of the turn."""
        try:
            self.handle_key(key)
        except Exception as e:  # noqa: BLE001
            _say(f"\n  {ROSE}Key {key!r} failed: {type(e).__name__}: {e}{RST}\n")

    def handle_key(self, key: str) -> None:
        try:
            self._handle_key(key)
        finally:
            if self._footer is not None:
                self._footer.poke()          # repaint on the footer's own thread: never stall key reading

    def _handle_key(self, key: str) -> None:
        from axon.ui.keybindings import translate
        footer, ed, chord = self._footer, self._ed, self._editor.resolver.pending
        if footer is not None and not chord and ed.search is None and footer.nav(translate("Footer", key) or key, not ed.buf):
            return
        if (translate("Task", key) or key) == "ctrl-b" and chord in ((), ("ctrl-x",)):
            self._editor.resolver.pending = ()
            self._background_running()
            return
        with self._lock:
            if footer is None:
                ed.dismissed = True             # no menu where it could not be seen
            outcome = self._editor.handle(key)
        if outcome is not None:
            self._act(*outcome)

    def _act(self, kind: str, value: Any) -> None:
        """What a key asked for, once the prompt is free again."""
        if kind == "submit":
            self._submit()
        elif kind == "turn":
            getattr(self, value)()
        elif kind == "finish" and str(value).startswith("/"):
            self._submit_line(value)
        else:                                   # a panel, an editor or another session: they need the whole terminal
            self._ed.notice = "that key works when Axon has finished its answer"

    def _submit(self) -> None:
        with self._lock:
            if prompt.clean_invisible(self._ed):
                return
            draft = (self._ed.buf, dict(self._ed.pastes)) if self._ed.pastes else None
            text, shown = self._take_text()
        self._submit_line(text, echo=shown, draft=draft)

    def _take_text(self) -> tuple[str, str]:
        return prompt.take_text(self._ed, self.agent, str(getattr(getattr(self.agent, "session", None), "active_session_id", "") or ""))

    def _frame(self, chrome: Any, status_rows: list[str], size: tuple[int, int]) -> tuple[list[str], tuple[int, int]]:
        """The prompt as the footer draws it, on the footer's thread."""
        with self._lock:
            if not self._mode_due:
                self._ed.mode = str(getattr(getattr(self.agent, "settings", None), "mode", "") or "")
            self._ed.status_rows = status_rows
            return prompt.build_frame(self._ed, chrome, size)

    def _click(self, row: int, col: int) -> None:
        with self._lock:
            key = self._ed.click(row, col)
        if key:
            self.handle_key(key)

    def _drag(self, key: str) -> None:
        with self._lock:
            self._ed.drag(key)

    def _cycle_mode(self) -> None:
        self._ed.mode = prompt.cycle_mode(self._ed.mode, 1, prompt.locked_modes())
        self._mode_due = time.monotonic() + MODE_SETTLES_S

    def _settle_mode(self, at_once: bool = False) -> None:
        """Give the turn the mode that Shift+Tab stopped at."""
        if not self._mode_due or not at_once and time.monotonic() < self._mode_due:
            return
        self._mode_due = 0.0
        if self._ed.mode != self.agent.settings.mode:
            self.agent.set_mode(self._ed.mode)

    def _toggle_tasks(self) -> None:
        from axon.ui.render import Spinner
        Spinner.show_tasks = not Spinner.show_tasks          # the task list under the spinner

    def _suspend_turn(self) -> None:
        self._suspend = hasattr(signal, "SIGTSTP")

    def _recall(self) -> None:
        """Up on an empty prompt: the message that waits last comes back, else the prompt before."""
        with self._lock:
            if not self._pull_back_queued():
                self._editor.do("history:prev")

    def _background_running(self) -> None:
        background = getattr(self.agent, "background_current_turn", None)
        if callable(background):
            try:
                background()                # the main loop says it: "Turn moved to the background"
            except Exception as e:
                _say(f"\n  {ROSE}Could not background the task: {e}{RST}\n")
        else:
            _say(f"\n  {SLATE}Backgrounding is not available for this turn.{RST}\n")

    def _pull_back_queued(self) -> bool:
        """Take the most recently queued message back into the editor."""
        queue = getattr(self.agent, "message_queue", None)
        take = getattr(queue, "pop_last_typed", None)
        item = take() if callable(take) else None
        if item is None:
            return False
        self._put_back(item)
        self._ed.dismissed = True
        if self._footer is not None:
            self._footer.notice("", 0.0)            # "#1 queued" is over
        return True

    def _put_back(self, item: Any) -> None:
        text, pastes = getattr(item, "draft", None) or (getattr(item, "text", "") or "", {})
        self._ed.set_text(text)
        self._ed.pastes = dict(pastes)

    def _edit_queued(self, item_id: int) -> None:
        """Take a waiting message back into the editor (a click on "edit"); a draft in progress is not overwritten."""
        with self._lock:
            queue = self.agent.message_queue
            item = next((it for it in queue.yours() if it.id == item_id), None)
            if item is None:
                return
            if self._ed.buf:
                if self._footer is not None:
                    self._footer.notice("send or clear what you are typing first", 3.0)
                return
            if queue.remove(item_id):
                self._put_back(item)

    def _send_now(self) -> None:
        """Queue the draft (if any) and interrupt the turn so the queue runs immediately."""
        with self._lock:
            line = self._take_text()[0]
        if line:
            self._submit_line(line, steer=False)
        queue = getattr(self.agent, "message_queue", None)
        if queue is not None and len(queue):
            _say(f"\n  {CYAN}⏩ Sending the queue now…{RST}\n")
            self._interrupt_turn()

    def _stop_background_agents(self) -> None:
        """Ctrl+X Ctrl+K twice within 3 s: cancel every running background subagent."""
        now = time.monotonic()
        if now - self._kill_armed > 3.0:
            self._kill_armed = now
            _say(f"\n  {GOLD}Press ctrl+x ctrl+k again to stop all background agents.{RST}\n")
            return
        self._kill_armed = 0.0
        manager = getattr(self.agent, "subagents", None)
        for name in ("cancel_all", "stop_all", "kill_all"):
            fn = getattr(manager, name, None) if manager is not None else None
            if callable(fn):
                try:
                    n = fn()
                    _say(f"\n  {MINT}⏹ Stopped background agents{f' ({n})' if isinstance(n, int) else ''}.{RST}\n")
                except Exception as e:
                    _say(f"\n  {ROSE}Could not stop background agents: {e}{RST}\n")
                return
        _say(f"\n  {SLATE}No background agents to stop.{RST}\n")

    def _interrupt_turn(self) -> None:
        cancel = getattr(self.agent, "cancel_current_turn", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass
        else:
            _thread.interrupt_main()
        if not self._interrupting:      # a second Esc while the turn winds down says nothing new
            self._interrupting = True
            if self._footer is not None and self._footer.height():
                self._footer.notice("⏹ Interrupting…", 5.0)      # printed, it would land in the middle of the answer
            else:
                _say(f"\n  {ROSE}⏹ Interrupting…{RST}\n")

    # ── submissions ────────────────────────────────────────────────────────
    def _submit_line(self, line: str, steer: bool = True, echo: str = "", draft: tuple[str, dict[int, str]] | None = None) -> None:
        """Route a completed line: side question, queue command, or a queued prompt that the
        agent loop delivers to the model between tool rounds (``steer=True``)."""
        if not line:
            return
        head = line.split(maxsplit=1)[0].lower()
        if head in ("/btw", "/ask", "/side", "/ptw"):
            question = line.split(maxsplit=1)[1].strip() if " " in line else ""
            if question:
                _say(f"\n  {GOLD}💬 Side question:{RST} {WHITE}{BOLD}{question}{RST}\n")
                threading.Thread(target=self._run_async_btw, args=(question,), daemon=True).start()
            return
        if head in ("/q", "/queue"):
            self._handle_queue_command(line)
            return
        footer = self._footer
        if head == "/main" and footer is not None and footer.work.back():
            footer.poke()
            return
        target = footer.reply_to if footer is not None and not prompt.for_axon(line) else None
        mgr = getattr(self.agent, "subagents", None)
        if target and mgr is not None and hasattr(mgr, "send"):
            try:
                from axon.agent.subagent import user_message
                kind, _task = user_message(self.agent, target, line)
                footer.notice(f"sent to {target}" if kind == "queued" else f"resumed {target}", 2.0)
            except Exception as e:  # noqa: BLE001 - ToolError says why it cannot be delivered
                footer.notice(f"not sent: {e}", 4.0)
            return
        if is_instant_command(line):
            threading.Thread(target=self._run_instant, args=(line,), daemon=True, name="InstantCommand").start()
            return
        if head.startswith("/") and "/" not in head[1:] or prompt.for_axon(line) and not head.startswith("/"):
            steer = False                   # it runs after the turn; steering would hand its text to the model
        queue = getattr(self.agent, "message_queue", None)
        if queue is not None:
            item = push_queued(queue, line, steer=steer)
            item.typed_text = line              # typed by a person: automatic memory may read it
            item.echo, item.draft = echo if echo != line else "", draft
            if footer is not None and footer.height():
                footer.poke()       # it lists what waits, above the prompt; the turn echoes the message when the model reads it
            else:
                from axon.agent.loop import STEER_STATE_TEXT
                state = STEER_STATE_TEXT.get(self._steer_state(), "") if steer else "runs after this answer"
                try:
                    item.shown = True
                except Exception:
                    pass
                _say(f"\n  {CYAN}\u203a you:{RST} {WHITE}{line}{RST}\n    {SLATE}{state}{RST}\n")

    def _steer_state(self) -> str:
        fn = getattr(self.agent, "steer_state", None)
        try:
            return fn() if callable(fn) else "next_step"
        except Exception:
            return "next_step"

    def _run_instant(self, line: str) -> None:
        """Run a read-only slash command right now, beside the running turn, instead of queueing it."""
        from axon.commands.registry import dispatch_command
        with _output_lock():
            try:
                sys.stdout.write("\n")
                dispatch_command(line, self.agent)
                sys.stdout.flush()
            except Exception as e:
                _say(f"\n  {ROSE}{line.split()[0]} failed: {e}{RST}\n")

    def _handle_queue_command(self, line: str) -> None:
        queue = getattr(self.agent, "message_queue", None)
        if queue is None:
            return
        arg = line.split(maxsplit=1)[1].strip() if " " in line else ""
        if not arg:
            if not queue.yours():
                _say(f"\n  {SLATE}📥 Queue is empty. Type /q <prompt> to add.{RST}\n")
            else:
                rows = [f"\n  {CYAN}📥 Queue ({len(queue.yours())} pending):{RST}\n"]
                for idx, it in enumerate(queue.yours()):
                    mark = " [held]" if it.held else " [next]" if idx == 0 else ""
                    rows.append(f"    {SLATE}#{it.id}{mark}:{RST} {WHITE}{it.text}{RST}\n")
                _say("".join(rows))
            return
        from axon.agent import queue_ops
        answer = queue_ops.command(self.agent, arg)
        if answer is not None:
            done, said = answer
            _say(f"\n  {MINT + '✓' if done else ROSE + '✗'} {said}{RST}\n")
            return
        item = queue.push(arg)
        item.typed_text = arg
        _say(f"\n  {CYAN}📥 Queued #{item.id} ({len(queue.yours())} pending):{RST} {WHITE}{arg}{RST}\n")

    def _run_async_btw(self, question: str) -> None:
        """Answer a side question with a separate model call that sees the recent conversation."""
        try:
            from axon.providers import provider_for
            from axon.ui.render import render_side_question_box
            from axon.commands.code_cmds import _BTW_SYSTEM, session_context
            settings = self.agent.settings
            side = provider_for(settings.model, settings)
            context_text, n_ctx = session_context(self.agent)
            prompt = (f"<session_context>\n{context_text}\n</session_context>\n\n"
                      f"Side question (answer it; do not continue the task): {question}") if n_ctx else question
            system = [{"type": "text", "text": _BTW_SYSTEM}]
            for _ in side.stream(model=settings.model, system=system, messages=[{"role": "user", "content": prompt}],
                                 tools=[], max_tokens=800, effort="low", thinking=False):
                pass
            turn = side.finalize()
            ledger = getattr(self.agent, "ledger", None)
            if ledger is not None and getattr(turn, "usage", None):
                try:
                    ledger.record(settings.model, turn.usage, tag="side_question")
                except TypeError:
                    try:
                        ledger.record(settings.model, turn.usage, source="side_question")
                    except Exception:
                        pass
                except Exception:
                    pass
            _record_btw(self.agent, question, turn.text or "")
            _say(f"\n{render_side_question_box(question, turn.text or '(no answer)')}\n\n")
        except Exception as e:
            _record_btw(self.agent, question, "", f"{type(e).__name__}: {e}")
            _say(f"\n  {ROSE}✗ Side question failed: {e}{RST}\n")
