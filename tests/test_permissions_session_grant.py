"""'Don't ask again this session' covers the command prefix the prompt shows, and nothing more."""
import json

import pytest

from axon.config import Settings
from axon.permissions import PermissionEngine
from axon.tools import create_default_registry

REG = create_default_registry()


def engine(ws):
    return PermissionEngine(Settings(workspace=ws, mode="default"))


def asks(e, cmd):
    return e.check(REG.get("Bash"), {"command": cmd}, "default").outcome == "ask"


@pytest.mark.parametrize("cmd, label, covered, not_covered", [
    ("npm test -- -x", "Bash(npm test:*)", ["npm test", "npm test 2>&1"], ["npm install x", "npm test && rm x", "npm test; curl x", "npm test $(rm x)"]),
    ("npm run build", "Bash(npm run build:*)", ["npm run build --dev"], ["npm run deploy"]),
    ("CI=1 npm test", "Bash(npm test:*)", ["npm test"], ["CI=1 npm publish"]),
    ("timeout 60 npm test", "Bash(npm test:*)", ["timeout 9 npm test"], ["timeout 60 rm x"]),
    ("python -m pytest tests/a.py", "Bash(python -m pytest:*)", ["python -m pytest -q"], ["python -c 1", "python -m http.server"]),
    ("python tool.py a", "Bash(python tool.py:*)", ["python tool.py b"], ["python other.py"]),
    # no prefix that is safe to repeat: this exact command
    ("rm -rf build", "Bash(rm -rf build)", ["rm -rf build"], ["rm -rf src", "rm build"]),
    ("rm *.o", "Bash(rm *.o)", ["rm *.o"], ["rm -rf src x.o"]),
    ("python -c 'print(1)'", "Bash(python -c 'print(1)')", [], ["python -c 'print(2)'"]),
    ("git -C sub push", "Bash(git -C sub push)", [], ["git push", "git -C sub reset"]),
    ("FOO=1 npm test", "Bash(FOO=1 npm test)", [], ["npm test", "FOO=1 npm publish"]),
    ("docker run img", "Bash(docker run img)", [], ["docker run other"]),
    ("sudo make", "Bash(sudo make)", [], ["sudo rm x"]),
    ("ssh host ls", "Bash(ssh host ls)", [], ["ssh host rm x"]),
    ("npm test && npm publish", "Bash(npm test && npm publish)", [], ["npm publish", "npm test", "npm test && npm install"]),
    ("a b\nrm x", "Bash(a b\nrm x)", [], ["a b rm x", "rm x"]),
    ("*", "Bash(*)", [], ["ls", "rm x"]),
])
def test_a_yes_for_the_session_covers_what_the_prompt_shows(tmp_path, cmd, label, covered, not_covered):
    e = engine(tmp_path)
    shown = str(e.session_rule_for("Bash", {"command": cmd}, tmp_path))
    assert str(e.grant_session("Bash", {"command": cmd})) == shown == label
    assert not asks(e, cmd)
    assert [c for c in covered if asks(e, c)] == []
    assert [c for c in not_covered if not asks(e, c)] == []
    assert not (tmp_path / ".axon").exists() and asks(engine(tmp_path), cmd)      # this session only


def test_a_deny_or_ask_rule_still_wins_and_other_tools(tmp_path):
    e = engine(tmp_path)
    e.add_session_rule("ask", "Bash(npm test:*)")
    e.grant_session("Bash", {"command": "npm test"})
    assert asks(e, "npm test")
    assert str(e.grant_session("Git", {"subcommand": "commit", "args": ["-m", "x"]})) == "Git(commit:*)"
    assert e.check(REG.get("Git"), {"subcommand": "push"}, "default").outcome == "ask"
    assert e.grant_session("Git", {"subcommand": "-C", "args": ["x", "push"]}) is None
    assert str(e.grant_session("WebFetch", {"url": "https://a.dev/x"})) == "WebFetch(domain:a.dev)"
    assert str(e.grant_session("Write", {"path": "a.txt", "content": ""})) == "Write"
    assert e.check(REG.get("Write"), {"path": "b.txt", "content": ""}, "default").outcome == "allow"
    before = len(e.session_rules)
    e.grant_session("Write", {"path": "c.txt", "content": ""})
    assert len(e.session_rules) == before
    json.dumps([str(r.rule) for r in e.list_rules()])


def test_piping_to_head_or_grep_is_not_a_new_question(tmp_path):
    e = engine(tmp_path)
    assert str(e.grant_session("Bash", {"command": "npm test 2>&1 | tail -20"})) == "Bash(npm test:*)"
    for cmd in ("npm test", "npm test | tail -n 50", "npm test 2>&1 | grep -i 'fail' | head", "npm test | wc -l"):
        assert not asks(e, cmd), cmd
    for cmd in ("npm test | tail -20 x", "npm test | grep a b", "npm test | grep -r a", "npm test | tee x", "npm test | sh", "tail -20"):
        assert asks(e, cmd), cmd
