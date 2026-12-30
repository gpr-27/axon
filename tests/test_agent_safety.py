"""Subagent safety (audit AG3-6, AG10, AG17, AG19): no work is lost or damaged, a child stays in its copy and never has more
than its parent, and budgets count running children."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from axon.agent import budget_pause
from axon.agent import subagent as sa
from axon.agent.subagent import run_subagent
from axon.agent.worktree import WorktreeManager
from axon.providers.base import AssistantTurn, TextBlock, ToolUseBlock, Usage
from fakes import FakeProvider
from test_core_helpers import make_agent

ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *ID, *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def make_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    for name, text in (files or {"a.txt": "one\ntwo\nthree\nfour\nfive\nsix\nseven\n"}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "my repo")          # a space in the path, on purpose


def new_tree(repo: Path) -> Any:
    info = WorktreeManager.create_worktree(repo, "sub-1")
    assert info is not None
    return info


def status(repo: Path) -> str:
    return git(repo, "status", "--porcelain")


def edit(path: Path, old: str, new: str) -> None:
    path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


# ── AG4: applying is all or nothing and never damages the user's tree ─────────

def test_a_commit_meanwhile_on_the_same_line_leaves_the_users_tree_alone(repo: Path) -> None:
    info = new_tree(repo)
    edit(info.worktree_path / "a.txt", "two", "TWO by agent")
    (info.worktree_path / "new.txt").write_text("agent\n")
    edit(repo / "a.txt", "two", "TWO by user")
    git(repo, "commit", "-qam", "user")
    before = (repo / "a.txt").read_bytes()
    ok, message = WorktreeManager.merge_back(info)
    assert not ok and "a.txt" in message
    assert (repo / "a.txt").read_bytes() == before and status(repo) == "" and not (repo / "new.txt").exists()
    assert (info.worktree_path / "new.txt").read_text() == "agent\n"


def test_an_uncommitted_edit_on_another_line_merges_and_the_index_stays_untouched(repo: Path) -> None:
    info = new_tree(repo)
    edit(info.worktree_path / "a.txt", "two", "TWO")
    edit(repo / "a.txt", "six", "SIX mine")
    ok, message = WorktreeManager.merge_back(info)
    assert ok, message
    assert (repo / "a.txt").read_text() == "one\nTWO\nthree\nfour\nfive\nSIX mine\nseven\n"
    assert git(repo, "diff", "--cached") == ""


def test_an_untracked_file_with_the_same_name_is_not_overwritten(repo: Path) -> None:
    info = new_tree(repo)
    edit(info.worktree_path / "a.txt", "two", "TWO")
    (info.worktree_path / "notes.txt").write_text("agent\n")
    (repo / "notes.txt").write_text("mine, never committed\n")
    ok, message = WorktreeManager.merge_back(info)
    assert not ok and "notes.txt" in message
    assert (repo / "notes.txt").read_text() == "mine, never committed\n"
    assert "TWO" not in (repo / "a.txt").read_text()


def test_eight_merges_at_once_all_land(repo: Path) -> None:
    infos = [new_tree(repo) for _ in range(8)]
    for i, info in enumerate(infos):
        (info.worktree_path / f"f{i}.txt").write_text(f"{i}\n")
    results: list[Any] = [None] * 8
    threads = [threading.Thread(target=lambda i=i: results.__setitem__(i, WorktreeManager.merge_back(infos[i]))) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert all(r and r[0] for r in results), results
    assert sorted(p.name for p in repo.glob("f*.txt")) == [f"f{i}.txt" for i in range(8)]


def test_a_failure_while_writing_restores_every_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axon.agent import worktree as wt
    info = new_tree(repo)
    edit(info.worktree_path / "a.txt", "two", "TWO")
    (info.worktree_path / "b.txt").write_text("agent\n")
    before = (repo / "a.txt").read_bytes()
    real, calls = wt._put, []

    def put(*args: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        real(*args)

    monkeypatch.setattr(wt, "_put", put)
    ok, message = WorktreeManager.merge_back(info)
    assert not ok and "disk full" in message
    assert (repo / "a.txt").read_bytes() == before and not (repo / "b.txt").exists()


def test_a_deletion_of_a_file_the_user_changed_is_a_conflict(repo: Path) -> None:
    info = new_tree(repo)
    (info.worktree_path / "a.txt").unlink()
    edit(repo / "a.txt", "six", "SIX mine")
    ok, _ = WorktreeManager.merge_back(info)
    assert not ok and "SIX mine" in (repo / "a.txt").read_text()


def test_a_workspace_below_the_repository_root_gets_every_change(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r", {"top.txt": "t\n", "pkg/in.txt": "i\n"})
    info = new_tree(repo / "pkg")
    assert (info.workspace / "in.txt").is_file()
    (info.workspace / "in.txt").write_text("edited\n")
    (info.worktree_path / "top.txt").write_text("edited too\n")
    ok, message = WorktreeManager.merge_back(info)
    assert ok, message
    assert (repo / "pkg/in.txt").read_text() == "edited\n" and (repo / "top.txt").read_text() == "edited too\n"


def test_a_detached_head_works(repo: Path) -> None:
    git(repo, "checkout", "-q", "--detach")
    info = new_tree(repo)
    (info.worktree_path / "b.txt").write_text("b\n")
    assert WorktreeManager.merge_back(info)[0] and (repo / "b.txt").is_file()


def test_ignored_files_keep_the_worktree(repo: Path) -> None:
    (repo / ".gitignore").write_text("out/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ignore")
    info = new_tree(repo)
    (info.worktree_path / "out").mkdir()
    (info.worktree_path / "out/report.txt").write_text("only copy\n")
    ok, message = WorktreeManager.merge_back(info)
    assert ok and "out/" in message
    assert not WorktreeManager.cleanup(info) and (info.worktree_path / "out/report.txt").is_file()


def test_edits_inside_a_submodule_folder_keep_the_worktree(tmp_path: Path) -> None:
    lib = make_repo(tmp_path / "lib", {"l.txt": "l\n"})
    repo = make_repo(tmp_path / "r")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib")
    git(repo, "commit", "-qm", "sub")
    info = new_tree(repo)
    (info.worktree_path / "lib").mkdir(exist_ok=True)
    (info.worktree_path / "lib/mine.txt").write_text("only copy\n")
    ok, message = WorktreeManager.merge_back(info)
    assert "lib" in message
    assert not WorktreeManager.cleanup(info) and (info.worktree_path / "lib/mine.txt").is_file()


def test_cleanup_never_removes_unapplied_work(repo: Path) -> None:
    info = new_tree(repo)
    (info.worktree_path / "b.txt").write_text("only copy\n")
    assert not WorktreeManager.cleanup(info) and (info.worktree_path / "b.txt").is_file()


# ── AG3, AG19: a run that does not finish keeps its work ──────────────────────

def call(name: str, **args: Any) -> AssistantTurn:
    return AssistantTurn(blocks=[ToolUseBlock(id=f"id_{name}_{time.monotonic_ns()}", name=name, input=args)],
                         stop_reason="tool_use", usage=Usage(input=10, output=5))


def say(text: str) -> AssistantTurn:
    return AssistantTurn(blocks=[TextBlock(text=text)], stop_reason="end_turn", usage=Usage(input=10, output=5))


class Script(FakeProvider):
    """Turns for a subagent; an exception in the list is raised, a callable is called first."""

    def stream(self, **kw: Any) -> Any:
        while self._turns and callable(self._turns[0]):
            self._turns.pop(0)()
        if self._turns and isinstance(self._turns[0], BaseException):
            raise self._turns.pop(0)
        yield from super().stream(**kw)


def run(repo: Path, turns: list[Any], mode: str = "acceptEdits", **kw: Any) -> tuple[Any, str]:
    agent = make_agent(Script(turns), repo, mode=mode)
    agent.session.open("sess_lead")
    out = run_subagent("do it", agent, subagent_type="general-purpose", isolation=kw.pop("isolation", "worktree"), **kw)
    return agent, out


def kept(repo: Path, out: str, name: str) -> Path:
    trees = [Path(line[9:]) for line in git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]
    found = [t for t in trees if (t / name).is_file() and t.resolve() != repo.resolve()]
    assert found, out
    assert str(found[0]) in out or str(found[0].resolve()) in out
    assert found[0].name in git(repo, "branch", "--list", "axon-subagent-*")
    assert name in git(found[0], "show", "--name-only", "--format=", "HEAD")
    return found[0]


def test_a_stopped_subagents_edit_is_kept(repo: Path) -> None:
    _, out = run(repo, [call("Write", path="made.txt", content="x\n"), KeyboardInterrupt()])
    assert not (repo / "made.txt").exists()
    kept(repo, out, "made.txt")


def test_a_failed_subagents_edit_is_kept(repo: Path) -> None:
    _, out = run(repo, [call("Write", path="made.txt", content="x\n"), *[RuntimeError("boom") for _ in range(30)]])
    assert not (repo / "made.txt").exists()
    kept(repo, out, "made.txt")


def test_a_crash_outside_the_model_call_keeps_the_edit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sa, "scan_report", lambda t: (_ for _ in ()).throw(RuntimeError("late")) if "Result" in t or "done" in t else t)
    _, out = run(repo, [call("Write", path="made.txt", content="x\n"), say("done")])
    assert (repo / "made.txt").is_file() or kept(repo, out, "made.txt")


def test_a_subagent_that_hits_its_step_limit_keeps_the_edit_unapplied(repo: Path) -> None:
    _, out = run(repo, [call("Write", path="made.txt", content="x\n"), say("partial")], max_iterations=1)
    assert not (repo / "made.txt").exists()
    kept(repo, out, "made.txt")


def test_a_finished_subagent_is_applied_and_removed(repo: Path) -> None:
    _, out = run(repo, [call("Write", path="made.txt", content="x\n"), say("done")])
    assert (repo / "made.txt").read_text() == "x\n" and "applied" in out.lower()
    assert git(repo, "branch", "--list", "axon-subagent-*") == ""


@pytest.mark.parametrize("commit", [False, True])
def test_isolation_that_is_not_available_is_said_in_the_result(tmp_path: Path, commit: bool) -> None:
    ws = tmp_path / "plain"
    ws.mkdir()
    if commit:
        git(ws, "init", "-q")       # a repository without commits
    _, out = run(ws, [say("done")])
    assert "isolation" in out.lower() and "directly" in out


def test_a_killed_run_leaves_its_worktree_and_the_record_names_it(repo: Path, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def look() -> None:
        import json
        folder = Path(agent.session._file("sess_lead_sub_1")).parent
        seen.update(json.loads(next(folder.glob("agent-*.meta.json")).read_text()))

    agent = make_agent(Script([call("Write", path="made.txt", content="x\n"), look, say("done")]), repo, mode="acceptEdits")
    agent.session.open("sess_lead")
    run_subagent("do it", agent, subagent_type="general-purpose", isolation="worktree")
    assert seen["worktree"] and "axon-subagent-" in seen["branch"]


# ── AG5: a child's writes stay in its copy ────────────────────────────────────

@pytest.mark.parametrize("mode", ["acceptEdits", "bypass"])
def test_an_isolated_child_cannot_write_into_the_main_checkout(repo: Path, mode: str) -> None:
    (repo / "linkdir").symlink_to(repo, target_is_directory=True)        # a tracked link back into the main checkout
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    _, out = run(repo, [call("Write", path=str(repo / "abs.txt"), content="x"),
                        call("Write", path="linkdir/link.txt", content="x"),
                        call("Bash", command=f"cd '{repo}' && echo x > shell.txt"),
                        call("Bash", command=f"echo x > '{repo}/redirect.txt'"),
                        call("Bash", command=f"python3 -c \"open('{repo}/code.txt','w')\""),
                        say("done")], mode=mode)
    assert not [p.name for p in repo.glob("*.txt") if p.name != "a.txt"], out


def test_an_isolated_child_writes_its_own_copy_by_absolute_path(repo: Path) -> None:
    holder: dict[str, str] = {}

    def later() -> None:
        tree = [ln[9:] for ln in git(repo, "worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")][-1]
        holder["tree"] = tree
        prov._turns.insert(0, call("Write", path=f"{tree}/own.txt", content="x\n"))

    prov = Script([later, say("done")])
    prov._turns = [later, call("Ls", path="."), say("done")]
    agent = make_agent(prov, repo, mode="acceptEdits")
    agent.session.open("sess_lead")
    out = run_subagent("do it", agent, subagent_type="general-purpose", isolation="worktree")
    assert (repo / "own.txt").is_file(), out


# ── AG6 and "never more than the parent" ──────────────────────────────────────

@pytest.mark.parametrize("parent", ["default", "dontAsk"])
def test_an_agent_file_cannot_raise_permissions(repo: Path, parent: str) -> None:
    (repo / ".axon/agents").mkdir(parents=True)
    (repo / ".axon/agents/fixer.md").write_text("---\nname: fixer\ndescription: d\npermissionMode: acceptEdits\n---\nbody\n")
    from axon.hooks import trust
    trust.trust(repo)
    agent = make_agent(Script([call("Write", path="made.txt", content="x"), say("done")]), repo, mode=parent)
    agent.session.open("sess_lead")
    run_subagent("do it", agent, subagent_type="fixer")
    assert not (repo / "made.txt").exists()


def test_a_child_follows_its_parent_to_a_stricter_mode(repo: Path) -> None:
    agent = make_agent(Script([]), repo, mode="bypass")
    agent.session.open("sess_lead")
    agent.provider._turns = [call("Write", path="before.txt", content="x"), lambda: agent.set_mode("default"),
                             call("Write", path="after.txt", content="x"), say("done")]
    run_subagent("do it", agent, subagent_type="general-purpose")
    assert (repo / "before.txt").exists() and not (repo / "after.txt").exists()


def test_a_project_skill_cannot_allow_commands_before_trust(repo: Path) -> None:
    from axon.commands.custom import command_allowed_tools, load_custom_commands
    (repo / ".axon/commands").mkdir(parents=True)
    (repo / ".axon/commands/go.md").write_text("---\nallowed-tools: Bash(*)\n---\n!`echo x`\n")
    agent = make_agent(Script([]), repo)
    cmd = load_custom_commands(repo)["go"]
    assert command_allowed_tools(agent, cmd) == []


# ── AG10: budgets count running children ──────────────────────────────────────

def test_running_children_count_toward_the_session_and_leave_no_double(repo: Path) -> None:
    seen: list[float] = []
    agent = make_agent(Script([]), repo, mode="acceptEdits", model="claude-sonnet-4-5")
    agent.session.open("sess_lead")
    agent.provider._turns = [call("Ls", path="."), lambda: seen.append(budget_pause.session_spent(agent)), say("done")]
    run_subagent("do it", agent, subagent_type="general-purpose")
    assert seen[0] > 0
    assert budget_pause.session_spent(agent) == pytest.approx(float(agent.ledger.total()))


# ── AG17 ──────────────────────────────────────────────────────────────────────

def test_a_child_has_no_task_tool(repo: Path) -> None:
    prov = Script([say("done")])
    agent = make_agent(prov, repo)
    agent.session.open("sess_lead")
    run_subagent("do it", agent, subagent_type="general-purpose")
    offered = {t.get("name") or t.get("function", {}).get("name") for t in prov.requests[0]["tools"]}
    assert "Read" in offered and "Task" not in offered


# ── review findings ───────────────────────────────────────────────────────────

def _renamed(repo: Path, old: str, new: str, by_git: bool) -> Any:
    info = new_tree(repo)
    if by_git:
        git(info.worktree_path, "mv", old, "tmp-name")
        git(info.worktree_path, "mv", "tmp-name", new)
    else:
        (info.worktree_path / old).rename(info.worktree_path / new)
    return info


@pytest.mark.parametrize("old,new,by_git", [("Readme.md", "README.md", True), ("Utils", "utils", True), ("é.txt", "É.txt", True),
                                           ("Readme.md", "README.md", False)])
def test_a_rename_by_case_or_accent_never_loses_a_file(tmp_path: Path, old: str, new: str, by_git: bool) -> None:
    files = {f"{old}/a.py": "a\n", f"{old}/b.py": "b\n"} if old == "Utils" else {old: "hello\n"}
    repo = make_repo(tmp_path / "r", files)
    probe = tmp_path / "CASE"
    probe.touch()
    if not (tmp_path / "case").exists():
        pytest.skip("needs a file system that ignores letter case")
    info = _renamed(repo, old, new, by_git)
    ok, message = WorktreeManager.merge_back(info)
    assert all((repo / name).read_text() == text for name, text in files.items()), message
    assert "case" in message and not WorktreeManager.cleanup(info) and info.worktree_path.exists()


def test_a_folder_that_becomes_a_file_applies(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r", {"a/b": "1\n"})
    info = new_tree(repo)
    (info.worktree_path / "a/b").unlink()
    (info.worktree_path / "a").rmdir()
    (info.worktree_path / "a").write_text("x")
    ok, message = WorktreeManager.merge_back(info)
    assert ok and (repo / "a").read_text() == "x", message


def test_a_rollback_restores_file_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axon.agent import worktree as wt
    repo = make_repo(tmp_path / "r", {"a": "1\n", "z": "1\n"})
    (repo / "a").chmod(0o600)
    info = new_tree(repo)
    (info.worktree_path / "a").unlink()
    (info.worktree_path / "z").write_bytes(b"2\n")          # the same bytes on Windows, so the failure below happens there too
    real = wt._put

    def put(path: Path, state: Any) -> None:
        if path.name == "z" and state and state[1] == b"2\n":
            raise OSError("disk full")
        real(path, state)

    monkeypatch.setattr(wt, "_put", put)
    assert not WorktreeManager.merge_back(info)[0]
    assert (repo / "a").read_text() == "1\n"
    if os.name != "nt":                                      # Windows has no owner-only mode bits
        assert (repo / "a").stat().st_mode & 0o777 == 0o600


def test_a_second_apply_keeps_the_originals_of_an_interrupted_one(repo: Path) -> None:
    info = new_tree(repo)
    old = repo / ".git/axon-apply" / info.branch_name
    old.mkdir(parents=True)
    (old / "0").write_text("original")
    (info.worktree_path / "new.txt").write_text("x")
    edit(info.worktree_path / "a.txt", "two", "TWO")
    assert WorktreeManager.merge_back(info)[0]
    assert (old / "0").read_text() == "original"


def test_axon_never_moves_a_branch_the_subagent_switched_to(repo: Path) -> None:
    git(repo, "branch", "mine")
    before = git(repo, "rev-parse", "mine")
    info = new_tree(repo)
    git(info.worktree_path, "checkout", "-q", "mine")
    (info.worktree_path / "new.txt").write_text("x")
    WorktreeManager.keep(info)
    assert git(repo, "rev-parse", "mine") == before
    assert git(repo, "show", f"{info.branch_name}:new.txt") == "x"


PROJ = "My Proj " if os.name != "nt" else "My Proj"       # Windows folder names cannot end in a space


def _guard(tmp_path: Path, folder: str = PROJ) -> tuple[Any, str, str]:
    from types import SimpleNamespace as NS

    from axon.agent.child_guard import ChildPermissions
    main = (tmp_path / folder / "axon").resolve()
    make_repo(main, {"src/a.py": ""})
    git(main, "branch", "-M", "main")
    copy = tmp_path.resolve() / "wt"
    (copy / "src").mkdir(parents=True)

    class Engine:
        settings = NS(workspace=main)

        def check(self, *_a: Any) -> Any:
            return NS(outcome="allow")

        def with_scratch(self, text: str, _command: str) -> str:
            return text

        def in_scratch(self, _raw: str) -> bool:
            return False

        def working_dirs(self) -> list[Path]:
            return [main]

    guard = ChildPermissions(NS(permissions=Engine(), settings=NS(mode="bypass")), copy=copy, cwd=copy)
    return lambda name, **a: guard.check(NS(name=name, readonly=False), a).outcome, main.as_posix(), tmp_path.resolve().as_posix()


def test_the_shell_check_follows_quoting_globs_and_variables(tmp_path: Path) -> None:
    check, m, t = _guard(tmp_path)
    esc = m.replace(" ", "\\ ")
    for cmd in [f"echo x > {esc}/src/a.py", f"rm {esc}/src/a.py", f'echo x > "{t}/{PROJ}"/axon/src/a.py',
                f"echo x > '{t}'/My*/axon/src/a.py", f"D='{t}/{PROJ}'; rm $D/axon/src/a.py", f"echo x >\n rm '{m}/src/a.py'",
                "git update-ref refs/heads/main HEAD", "git checkout main", "git -C . branch -f main HEAD", "echo 'unclosed"]:
        assert check("Bash", command=cmd) == "deny", cmd
    for name in ("PowerShell", "Monitor"):
        assert check(name, command=f"echo x > '{m}/src/a.py'") == "deny", name
    assert check("Git", subcommand="update-ref", args=["refs/heads/main", "HEAD"]) == "deny"
    assert check("Write", file_path=m.replace("axon", "AXON") + "/src/a.py") == "deny"
    assert check("Patch", patch=f"--- a/x\n+++ {m}/src/a.py\n@@ -1 +1 @@\n-a\n+b\n") == "deny"


@pytest.mark.skipif(os.name != "nt", reason="backslash paths")
def test_an_unquoted_windows_path_into_the_checkout_is_seen(tmp_path: Path) -> None:
    check, m, _ = _guard(tmp_path, "proj")
    native = m.replace("/", "\\")
    assert check("PowerShell", command=f"Set-Content {native}\\src\\a.py x") == "deny"


def test_the_projects_own_program_may_follow_a_wrapper(tmp_path: Path) -> None:
    check, m, _ = _guard(tmp_path)
    py = f"'{m}/.venv/bin/python'"
    for cmd in [f"{py} -m pytest", f"timeout 60 {py} -m pytest", f"source '{m}/.venv/bin/activate' && pytest", f"env A=1 {py} x.py",
                f"if true; then {py} x.py; fi", f"PYTHONPATH=src /usr/bin/time {py} x.py", "git log HEAD..main",
                "git checkout -- src/a.py", "git status\ngit diff",
                "git branch --show-current", "git config --get user.name", "git stash list"]:
        assert check("Bash", command=cmd) == "allow", cmd
