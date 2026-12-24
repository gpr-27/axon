"""Work on a real repository with the real program: S1 to S4, S8 (with E), S20."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

import pytest
from rig import bash, by_word, wait

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX only")


def tool(name: str, **args):
    return {"tool": name, "args": args}


def _results(fake_llm) -> str:
    return "\n".join(t for r in fake_llm.completion_requests() for t in r.tool_results())


def test_s1_analyse_a_repository_and_change_it(axon_git_env, fake_llm):
    ws = axon_git_env.workspace
    (ws / "shop").mkdir()
    (ws / "shop" / "price.py").write_text("TAX = 0.05\n\ndef total(x):\n    return x * (1 + TAX)\n")
    fake_llm.default_script = by_word(RAISE=[tool("Glob", pattern="**/*.py"), tool("Grep", pattern="TAX", output_mode="content"),
                                             tool("Read", file_path=str(ws / "shop" / "price.py")),
                                             tool("Edit", file_path=str(ws / "shop" / "price.py"), old_string="TAX = 0.05", new_string="TAX = 0.18")])
    r = axon_git_env.run(["-p", "RAISE the tax to 18 percent", "--mode", "acceptEdits"])
    assert r.code == 0 and "Done RAISE" in r.stdout, r
    assert (ws / "shop" / "price.py").read_text().startswith("TAX = 0.18\n")
    assert "shop/price.py" in _results(fake_llm) and "TAX = 0.05" in _results(fake_llm)


def test_s2_a_feature_over_several_files(axon_git_env, fake_llm):
    ws = axon_git_env.workspace
    (ws / "app.py").write_text("def main():\n    return 'hi'\n")
    check = f"{shlex.quote(sys.executable)} -c 'import app; print(app.main())'"
    fake_llm.default_script = by_word(FEATURE=[
        tool("Write", file_path=str(ws / "greet.py"), content="def greet(n):\n    return f'hello {n}'\n"),
        tool("Read", file_path=str(ws / "app.py")),
        tool("Edit", file_path=str(ws / "app.py"), old_string="def main():\n    return 'hi'", new_string="from greet import greet\n\ndef main():\n    return greet('ann')"),
        tool("Write", file_path=str(ws / "test_greet.py"), content="from app import main\n\ndef test_main():\n    assert main() == 'hello ann'\n"),
        bash(check)])
    r = axon_git_env.run(["-p", "add the greeting FEATURE", "--mode", "acceptEdits", "--allowedTools", "Bash"])
    assert r.code == 0, r
    assert "hello ann" in _results(fake_llm)
    assert subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_greet.py"], cwd=ws).returncode == 0


def test_s3_debug_a_failing_test(axon_git_env, fake_llm):
    ws = axon_git_env.workspace
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (ws / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    run = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider test_calc.py"
    fake_llm.default_script = by_word(FIX=[bash(run), tool("Read", file_path=str(ws / "calc.py")),
                                           tool("Edit", file_path=str(ws / "calc.py"), old_string="a - b", new_string="a + b"), bash(run)])
    r = axon_git_env.run(["-p", "FIX the failing test", "--mode", "acceptEdits", "--allowedTools", "Bash"])
    assert r.code == 0, r
    seen = fake_llm.completion_requests()[-1].tool_results()
    assert "1 failed" in seen[0] and "1 passed" in seen[-1], seen
    assert (ws / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"


def test_s4_a_long_conversation_keeps_its_requirements_over_repeated_compaction(svc, fake_llm):
    fake_llm.default_script = by_word(PAD=[{"text": "filler answer. " * 400}])
    svc.start()
    term, out = svc.terminal()
    sid = term.session

    def say(text):
        term.send(text)
        wait(lambda: not svc.state(sid)["busy"], f"the answer to {text[:30]}", 90)

    say("Requirement: the codename is ZANZIBAR-7 and the folder legacy/ must never be edited.")
    compacted = 0
    for round_ in range(3):
        for n in range(4):
            say(f"PAD {round_}.{n} " + "more words here. " * 100)
        before = len(fake_llm.completion_requests())
        say("/compact")
        wait(lambda: len(fake_llm.completion_requests()) > before, "the summary request", 60)
        wait(lambda: not svc.state(sid)["busy"], "compaction")
        compacted += sum(1 for e in svc.events(sid) if "compact" in e["type"]) > compacted
    say("what must you never do?")
    last = fake_llm.completion_requests()[-1]
    told = last.system_text + str(last.messages)
    assert "ZANZIBAR-7" in told and "legacy/" in told, told[-3000:]
    assert "PAD 0.0" not in str(last.messages), "nothing was compacted"


def test_s8_and_e_several_subagents_in_their_own_worktrees(axon_git_env, fake_llm):
    ws = axon_git_env.workspace
    (ws / "shared.txt").write_text("base\n")
    subprocess.run("git add -A && git commit -qm init", shell=True, cwd=ws, env=axon_git_env.env, check=True)

    def work(name):
        return [bash("pwd"), tool("Write", file_path=f"{name}.txt", content=f"{name} was here\n"),
                tool("Write", file_path=str(ws / f"escape-{name}.txt"), content="outside\n")]

    fake_llm.default_script = by_word(
        LEAD=[tool("Task", description="do alpha", prompt="ALPHA part", isolation="worktree", run_in_background=False),
              tool("Task", description="do beta", prompt="BETA part", isolation="worktree", run_in_background=False)],
        ALPHA=work("alpha"), BETA=work("beta"))
    r = axon_git_env.run(["-p", "LEAD the two parts", "--mode", "acceptEdits", "--allowedTools", "Bash", "Task"], timeout=120)
    assert r.code == 0, r
    seen = _results(fake_llm)
    roots = [line for line in seen.splitlines() if "worktree" in line.lower() and line.startswith("/")]
    assert len(set(roots)) == 2 and str(ws) not in roots, seen[:3000]
    assert (ws / "alpha.txt").read_text() == "alpha was here\n" and (ws / "beta.txt").read_text() == "beta was here\n"
    assert not list(ws.glob("escape-*")), "a subagent wrote into the main tree by its full path"
    assert (ws / "shared.txt").read_text() == "base\n"


def test_s20_the_provider_fails_and_comes_back(svc, fake_llm):
    broken = {"on": True}
    healthy = by_word()

    def answer(req):
        return [{"error": 529, "retry_after": 0}] if broken["on"] else healthy(req)
    from fake_llm import script_from_rules
    fake_llm.default_script = script_from_rules(answer)
    svc.start()
    term, out = svc.terminal()
    sid = term.session
    term.send("first question")
    wait(lambda: "retries exhausted" in out.getvalue(), "the plain error", 90)
    svc.idle(sid)
    assert len(fake_llm.completion_requests()) > 1, "no retry"
    assert "Your message was not answered" in out.getvalue() and svc.proc.poll() is None
    broken["on"] = False
    term.send("/retry")
    wait(lambda: "OK, noted." in out.getvalue(), "the answer after the outage", 60)
    assert fake_llm.completion_requests()[-1].last_user_text().endswith("first question")
