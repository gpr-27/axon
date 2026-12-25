"""Deny and ask rules see a command however it is written; an allow rule does not cover what hides beside it."""
import pytest

from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.permissions import PermissionEngine
from axon.tools import create_default_registry
from axon.tools.base import ToolContext

REG = create_default_registry()


def engine(ws, mode="bypass", **rules):
    e = PermissionEngine(Settings(workspace=ws, mode=mode))
    for kind, specs in rules.items():
        for spec in specs:
            e.add_session_rule(kind, spec)
    return e


def outcome(e, cmd, mode=None):
    return e.check(REG.get("Bash"), {"command": cmd}, mode).outcome


DISGUISED = ["setsid rm x", "ionice -c3 rm x", "xargs -n1 rm", "find . -exec rm {} ;", "$'\\x72m' x", "X=rm; $X x", "{rm,x}", "coproc rm x",
             "function f { rm x; }", "f() { rm x; }; f", "trap 'rm x' EXIT", "bash <<< 'rm x'", "case x in x) rm y;; esac", "case x in a) ls;; b) rm y;; esac",
             ">o rm y", "2>/dev/null rm y", "exec -a n rm y", "bash -o pipefail -c 'rm x'", "su -c 'rm x'", "caffeinate -i rm x", "\\rm x",
             "git -C . push", "git -c a=b push", "git --no-pager push origin", "git --git-dir=.git push", "env -u X git push"]


@pytest.mark.parametrize("cmd", DISGUISED)
def test_a_deny_rule_sees_the_command_however_it_is_written(tmp_path, cmd):
    assert outcome(engine(tmp_path, deny=["Bash(rm:*)", "Bash(git push:*)"]), cmd) == "deny"


def test_a_deny_rule_does_not_reach_words_that_are_only_text(tmp_path):
    e = engine(tmp_path, deny=["Bash(rm:*)", "Bash(git push:*)"])
    for cmd in ("echo rm x", "sudo ls rm", "git log --grep push", "grep -r rm src", "timeout 5 echo rm", "git commit -m 'git push'", "xargs -n1 echo rm"):
        assert outcome(e, cmd) == "allow", cmd


def test_an_allow_rule_does_not_cover_a_case_branch_or_a_pager(tmp_path):
    e = engine(tmp_path, "default", allow=["Bash(npm test:*)", "Bash(git status:*)"])
    for cmd in ("case x in x) rm y;; esac; npm test", "case x in (x) rm y;; esac; npm test", "PAGER=./evil git status"):
        assert outcome(e, cmd) == "ask", cmd
    assert outcome(e, "GIT_PAGER=cat git status") == "allow"


def test_a_read_rule_follows_cd_globs_and_the_shells_folder(tmp_path):
    (tmp_path / ".env").write_text("K=1")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "k").write_text("s")
    e = engine(tmp_path, deny=["Read(./.env)", "Read(secrets/**)"])
    for cmd in ("cat .e*", "cd secrets && cat k", "tac .env", "awk 1 .env", "dd if=.env", "echo $(<.env)", "git diff --no-index /dev/null .env"):
        assert outcome(e, cmd) == "deny", cmd
    bash = create_default_registry().get("Bash")
    ctx = ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))
    bash.run({"command": "cd secrets"}, ctx)
    assert e.check(bash, {"command": "cat k"}).outcome == "deny"


def test_a_git_rule_applies_whatever_folder_the_call_names(tmp_path):
    e = engine(tmp_path, deny=["Git(push:*)"])
    git = REG.get("Git")
    for args in ({"subcommand": "push"}, {"subcommand": "push", "path": "sub"}, {"subcommand": "-C", "args": ["sub", "push"]}, {"subcommand": "push", "args": ["-C", "sub"]}):
        assert e.check(git, args).outcome == "deny", args
    assert e.check(git, {"subcommand": "status", "path": "sub"}).outcome == "allow"


def test_the_shell_folder_name_may_end_in_a_space_and_so_may_a_command(tmp_path):
    (tmp_path / "my files ").mkdir()
    (tmp_path / "my files " / "f").write_text("inside")
    bash = create_default_registry().get("Bash")
    ctx = ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))
    assert bash.run({"command": "ls my\\ files\\ "}, ctx) == "f"
    bash.run({"command": "cd 'my files '"}, ctx)
    assert bash.run({"command": "cat f"}, ctx).startswith("inside")
    assert bash.run({"command": "echo hi \\"}, ctx).splitlines()[0].strip() == "hi"


HIDDEN = ["r\\\nm x", "echo a # it's\nrm x", "cat <<EOF\ndon't\nEOF\nrm x", "cat <<E\n'\nE\nrm x\ncat <<E\n'\nE", "echo # \\\nrm x",
          "FOO+=1 rm x", "a[0]=1 rm x", "rm${IFS}x", "nocorrect rm x", "=rm x", "cat $PWD/.env", "cat ~+/.env", "X=.env; cat $X", "source .env"]


@pytest.mark.parametrize("cmd", HIDDEN)
def test_comments_heredocs_and_joined_lines_hide_nothing(tmp_path, cmd):
    (tmp_path / ".env").write_text("K=1")
    assert outcome(engine(tmp_path, deny=["Bash(rm:*)", "Read(./.env)"]), cmd) == "deny"
    if "rm" in cmd:
        assert outcome(engine(tmp_path, "default", allow=["Bash(echo:*)", "Bash(cat:*)"]), cmd) != "allow"
    assert engine(tmp_path).check(REG.get("Read"), {"file_path": "~nobody_here/x"}, "default").outcome == "allow"


def test_a_function_definition_is_not_the_command_it_is_named_after(tmp_path):
    assert outcome(engine(tmp_path, "default", allow=["Bash(echo:*)"]), "echo () ( rm x ); echo") == "ask"
    assert outcome(engine(tmp_path, "default", allow=["Bash(echo:*)"]), "echo ok # it's fine") == "allow"
