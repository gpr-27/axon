"""G49: auto mode does not use allow rules broad enough to run any code; deny and ask rules still win."""
from __future__ import annotations

import pytest

from axon.permissions.engine import PermissionEngine, broad_allow_rule
from axon.permissions.rules import parse_rule
from axon.tools.shell import BashTool

BROAD = ["Bash", "Bash(*)", "Bash(python*)", "Bash(python:*)", "Bash(python3.12 -c *)", "Bash(py*)", "Bash(/usr/bin/python3 *)",
         "Bash(FOO=1 node -e *)", "Bash(* --help)", "Bash(npm run *)", "Bash(npm *)", "Bash(npx:*)", "Bash(sh -c *)",
         "Bash(uv run *)", "Bash(python -m *)", "Bash(make *)", "Bash(docker exec *)"]
NARROW = ["Bash(git status:*)", "Bash(npm test *)", "Bash(npm run build *)", "Bash(python -m pytest *)",
          "Bash(python manage.py test *)", "Bash(python script.py)", "Bash(ls *)", "Bash(git*)"]


@pytest.mark.parametrize("spec", BROAD)
def test_broad(spec: str) -> None:
    assert broad_allow_rule(parse_rule(spec))


@pytest.mark.parametrize("spec", NARROW)
def test_narrow(spec: str) -> None:
    assert not broad_allow_rule(parse_rule(spec))


def test_auto_sets_broad_rules_aside_and_gives_them_back(settings) -> None:
    engine = PermissionEngine(settings)
    engine.add_session_rule("allow", "Bash(python*)")
    engine.add_session_rule("allow", "Bash(npm test *)")
    bash = BashTool()
    run = {"command": "python -c 'print(1)'"}
    assert engine.check(bash, run, "default").outcome == "allow"
    assert engine.check(bash, run, "auto").outcome == "ask"            # the classifier decides
    assert engine.check(bash, run, "default").outcome == "allow"
    assert engine.check(bash, {"command": "npm test -- x"}, "auto").outcome == "allow"
    engine.add_session_rule("deny", "Bash(python -c *)")
    engine.add_session_rule("ask", "Bash(npm test *)")
    assert engine.check(bash, run, "auto").outcome == "deny"
    asked = engine.check(bash, {"command": "npm test -- x"}, "auto")
    assert asked.outcome == "ask" and asked.hard
