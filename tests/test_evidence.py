"""What a turn changed and what checked it: command recognition, coverage, the one line, goal mode, subagents."""
from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from axon.agent import evidence as E
from axon.cli import _print_turn
from axon.ui import history_view
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent
from tests.test_goal import goal_agent, goal_events, text_turn, verdict


@pytest.mark.parametrize("command,kind", [
    ("pytest -q", "test"), ("cd sub && uv run pytest tests/a.py", "test"), ("FOO=1 python3 -m pytest", "test"),
    ('"/a b/.venv/bin/python" -m unittest', "test"), ("poetry run mypy src", "type check"), ("ruff check .", "lint"),
    ("npm test", "test"), ("npm run test:unit -- --ci", "test"), ("pnpm typecheck", "type check"), ("yarn build", "build"),
    ("npx --yes tsc --noEmit", "type check"), ("npx eslint src", "lint"), ("go test ./...", "test"), ("go vet ./...", "lint"),
    ("cargo test", "test"), ("cargo clippy -- -D warnings", "lint"), ("cargo test --no-run", "build"),
    ("./mvnw -q verify", "test"), ("mvn -DskipTests package", "build"), ("./gradlew :app:test", "test"),
    ("make", "build"), ("make -C sub test", None), ("make check", "lint"), ("timeout 60 make test", "test"),
    ("bash -lc 'cd x && pytest'", "test"), ("python test_thing.py", "test"),
])
def test_recognised_checks(command: str, kind: str | None) -> None:
    found = [s[0] for s in E._analyse(command) if s[0]]
    if kind is None:            # "-C sub": the target is still a test
        kind = "test"
    assert found == [kind], command


@pytest.mark.parametrize("command", [
    "pytest --version", "pytest --collect-only", "ruff format .", "npm install", "npm run start", "make clean",
    "git commit -m 'run pytest'", "echo pytest", "cat <<'EOF' > run.sh\npytest\nEOF", "# pytest\nls", "python app.py",
])
def test_not_checks(command: str) -> None:
    assert not [s for s in E._analyse(command) if s[0]], command


def bash(command: str, content: str = "ok", changes: tuple[str, ...] = (), is_error: bool = False, led: Any = None) -> E.Ledger:
    led = led or E.Ledger()
    led.add(E._facts(led, "Bash", {"command": command}, content, is_error, [type("C", (), {"path": p}) for p in changes]))
    return led


def edit(led: E.Ledger, path: str = "a.py") -> E.Ledger:
    led.add(E._facts(led, "Edit", {"path": path}, "edited", False, ()))
    return led


FAIL = "Command exited with non-zero code 1.\nOutput:\nboom"


def test_the_line_says_what_covered_the_last_change() -> None:
    led = bash("pytest -q", led=edit(E.Ledger()))
    assert E.summary(led)["state"] == "passed" and "`pytest -q` passed" in E.summary(led)["text"]
    assert E.summary(edit(led))["text"] == "Changed 1 file, not checked: no check ran after the last change."
    bash("pytest -q", FAIL, led=led)
    assert E.summary(led)["text"] == "Check failed after the last change: `pytest -q` (exit 1)."
    bash("pytest -q", led=led)                       # the same check passing clears its failure
    assert E.summary(led)["state"] == "passed"
    bash("ruff check .", FAIL, led=led)              # another one failing is not cleared by it
    assert E.summary(led)["state"] == "failed"


@pytest.mark.parametrize("command", ["pytest | tail -5", "pytest || true", "pytest; echo done", "pytest &",
                                     "ruff check --exit-zero .", "pytest 2>&1 | head"])
def test_a_hidden_exit_status_is_not_a_pass(command: str) -> None:
    data = E.summary(bash(command, led=edit(E.Ledger())))
    assert data["state"] == "unchecked" and "hidden" in data["text"], data


@pytest.mark.parametrize("command", ["set -o pipefail; pytest | tail -5", "pytest 2>&1", "cd x; pytest",
                                     "set -e\npytest\necho ok", "pytest && echo ok"])
def test_an_exit_status_that_reaches_the_shell_counts(command: str) -> None:
    assert E.summary(bash(command, led=edit(E.Ledger())))["state"] == "passed", command


def test_changes_made_by_commands() -> None:
    assert E.summary(bash("sed -i s/a/b/ a.py", changes=("a.py",)))["state"] == "unchecked"
    assert E.summary(bash("sed -i s/a/b/ a.py && pytest", changes=("a.py",)))["state"] == "passed"
    assert E.summary(bash("pytest && sed -i s/a/b/ a.py", changes=("a.py",)))["state"] == "unchecked"
    assert E.summary(bash("pytest", changes=("report.xml",))) is None          # what a check writes is not an edit
    assert E.summary(bash("ruff check --fix .", changes=("a.py",)))["state"] == "passed"


def test_documents_and_quiet_turns_say_nothing() -> None:
    assert E.summary(edit(E.Ledger(), "docs/x.md")) is None
    assert E.summary(edit(E.Ledger(), "LICENSE")) is None
    assert E.summary(bash("pytest", FAIL)) is None
    assert E.summary(edit(E.Ledger(), "requirements.txt"))["state"] == "unchecked"
    led = bash("pytest", led=edit(E.Ledger()))
    assert E.summary(edit(led, "README.md"))["state"] == "passed"      # a document edit does not undo a check


def test_diagnostics_speak_only_for_their_file() -> None:
    led = edit(edit(E.Ledger(), "a.py"), "b.py")
    led.add(E._facts(led, "LSP", {"action": "diagnostics", "path": "a.py"}, "No diagnostics for a.py.", False, ()))
    assert E.summary(led)["state"] == "unchecked"
    led.add(E._facts(led, "LSP", {"action": "diagnostics", "path": "b.py"}, "1 diagnostic(s), 1 error(s):\nb.py:1:1 error: x",
                     False, ()))
    assert E.summary(led)["state"] == "failed"


def test_background_check_counts_from_its_start() -> None:
    led = edit(E.Ledger())
    led.add(E._facts(led, "Bash", {"command": "pytest", "run_in_background": True}, "Started background shell bash_1 (pid 1)", False, ()))
    assert "no result yet" in E.summary(led)["text"]
    done = "[bash_1] exited with code 0 · 3s · pytest\nok"
    edit(led)                                        # edited while it ran: it did not see this
    led.add(E._facts(led, "BashOutput", {"shell_id": "bash_1"}, done, False, ()))
    assert E.summary(led)["state"] == "unchecked"


def test_a_failed_check_carries_into_the_next_turn(workspace: Path) -> None:
    agent = make_agent(FakeProvider([]), workspace)
    E.start_turn(agent)
    E.record(agent, "Bash", {"command": "pytest"}, FAIL, False)
    E.start_turn(agent)
    assert "`pytest` failed" in E.goal_blocker(agent) and E.finish(agent) is None


def test_the_module_never_raises() -> None:
    E.record(object(), "Bash", None, None, False, 5)
    E.start_turn(None)
    assert E.finish(None) is None and E.goal_blocker(None) == "" and E.handoff(None, None) == ""


# ─── through a real turn ────────────────────────────────────────────────────

def unit(ok: bool) -> tuple[str, dict[str, Any]]:
    return ("Bash", {"command": f"{shlex.quote(Path(sys.executable).as_posix())} -m unittest -q t_{'ok' if ok else 'bad'}"})


@pytest.fixture
def project(workspace: Path) -> Path:
    for name, ok in (("t_ok", "True"), ("t_bad", "False")):
        (workspace / f"{name}.py").write_text(
            f"import unittest\nclass T(unittest.TestCase):\n    def test(self):\n        self.assertTrue({ok})\n")
    return workspace


WRITE = ("Write", {"path": "x.py", "content": "x = 1\n"})


def test_turn_line_in_result_transcript_and_print_mode(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent = make_agent(FakeProvider(scripted(WRITE, "All tested and working.")), project)
    _print_turn(agent, "write x", "json")
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{"):])
    assert payload["verification"]["state"] == "unchecked"          # whatever the model claims
    records = [r for r in history_view._records(history_view.session_file(agent)) if r.get("type") == "verification"]
    assert len(records) == 1 and records[0]["data"]["text"] == payload["verification"]["text"]
    from axon.features import dashboard
    notes = [e["text"] for e in dashboard.load_transcript(history_view.session_file(agent)).entries if e["kind"] == "note"]
    assert notes == [payload["verification"]["text"]]
    res = agent.run_turn("thanks")
    assert res.verification is None


def test_turn_line_when_checked(project: Path) -> None:
    agent = make_agent(FakeProvider(scripted(WRITE, unit(True), "done")), project)
    assert agent.run_turn("write x").verification["state"] == "passed"


def test_goal_does_not_accept_done_over_a_failed_check(project: Path) -> None:
    turns = [*scripted(WRITE, unit(False), "done"), text_turn("done, really"), text_turn("still done")]
    agent, prov, events = goal_agent(project, turns)
    res = agent.run_turn("write x")
    assert res.final_text == "still done" and res.verification["state"] == "failed"
    assert len(prov.requests) == 5                                  # sent back twice, no grader call, no loop
    ev = goal_events(events)
    assert [e.summary.split(":")[0] for e in ev] == ["Not done yet", "Not done yet", "Not verified"]
    assert "t_bad" in ev[0].summary and "exit code 1" in ev[0].summary
    assert "t_bad" in str(prov.requests[3]["messages"][-1])


def test_goal_is_graded_once_the_check_passes(project: Path) -> None:
    turns = scripted(WRITE, unit(False), "done")[:-1] + [text_turn("done")]
    turns += scripted(("Write", {"path": "t_fix.py", "content": "import t_bad\n"}), ("Bash", {"command": "sed -i.bak s/False/True/ t_bad.py"}), unit(False), "fixed")
    agent, prov, events = goal_agent(project, [*turns, verdict("satisfied")])
    res = agent.run_turn("write x")
    assert res.verification["state"] == "passed" and goal_events(events)[-1].verdict == "satisfied"


def test_a_subagents_facts_reach_the_lead(project: Path) -> None:
    turns = scripted(("Task", {"description": "write", "prompt": "write x.py", "run_in_background": False}),
                     WRITE, "I wrote it and all tests pass.", "ok")
    prov = FakeProvider(turns)
    agent = make_agent(prov, project)
    res = agent.run_turn("delegate")
    report = str(prov.requests[-1]["messages"][-1])
    assert "Recorded by Axon from tool results" in report and "not checked" in report
    assert res.verification["state"] == "unchecked" and res.verification["files"] == ["x.py"]


@pytest.mark.parametrize("command", ["alias pytest=true; pytest", "trap 'exit 0' EXIT; pytest", "pytest() { :; }; pytest",
                                     "function pytest { :; }; pytest"])
def test_a_line_that_redefines_the_check_does_not_count(command):
    agent = SimpleNamespace(is_subagent=False)
    E.start_turn(agent)
    E.record(agent, "Edit", {"path": "a.py"}, "ok", False)
    E.record(agent, "Bash", {"command": command}, "ok", False)
    assert E.summary(E.ledger(agent))["state"] == "unchecked"


@pytest.mark.parametrize("is_error", [False, True])
def test_a_failed_check_is_failed_however_the_tool_reports_it(is_error):
    agent = SimpleNamespace(is_subagent=False)
    E.start_turn(agent)
    E.record(agent, "Edit", {"path": "a.py"}, "ok", False)
    E.record(agent, "Bash", {"command": "pytest -q"}, "Command exited with non-zero code 1.\n1 failed", is_error)
    assert E.summary(E.ledger(agent))["state"] == "failed"


@pytest.mark.parametrize("is_error", [False, True])
def test_a_failed_background_check_is_failed_however_the_tool_reports_it(is_error):
    agent = SimpleNamespace(is_subagent=False)
    E.start_turn(agent)
    E.record(agent, "Edit", {"path": "a.py"}, "ok", False)
    E.record(agent, "Bash", {"command": "pytest -q", "run_in_background": True}, "Started background shell bash_1", False)
    E.record(agent, "BashOutput", {"shell_id": "bash_1"}, "[bash_1] exited with code 1 · 3s · pytest -q\n1 failed", is_error)
    assert E.summary(E.ledger(agent))["state"] == "failed"


def test_a_background_check_that_passed_counts_unless_a_file_changed_after_it_started():
    def run(edit_after: bool) -> str:
        agent = SimpleNamespace(is_subagent=False)
        E.start_turn(agent)
        E.record(agent, "Edit", {"path": "a.py"}, "ok", False)
        E.record(agent, "Bash", {"command": "pytest -q", "run_in_background": True}, "Started background shell bash_1", False)
        assert "no result yet" in E.summary(E.ledger(agent))["text"]
        if edit_after:
            E.record(agent, "Edit", {"path": "b.py"}, "ok", False)
        E.record(agent, "BashOutput", {"shell_id": "bash_1"}, "[bash_1] exited with code 0 · 3s · pytest -q\n1 passed", False)
        return E.summary(E.ledger(agent))["state"]
    assert run(False) == "passed" and run(True) == "unchecked"
