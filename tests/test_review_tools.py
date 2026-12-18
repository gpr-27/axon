"""Regression tests for the tools/, hooks/ and permissions/ review."""
from __future__ import annotations

from pathlib import Path

import pytest

from axon.agent.state import FileState, TodoState
from axon.permissions.engine import PermissionEngine
from axon.tools import create_default_registry
from axon.tools.base import ToolContext


@pytest.fixture
def outside(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("outside").resolve()
    (d / "secret.txt").write_text("TOPSECRET\n", encoding="utf-8")
    return d


@pytest.fixture
def engine(settings) -> PermissionEngine:
    return PermissionEngine(settings)


def _ctx(workspace: Path, settings) -> ToolContext:
    return ToolContext(workspace=workspace, file_state=FileState(), todos=TodoState(), settings=settings)


def test_quoted_and_file_uri_paths_are_checked_as_the_tool_opens_them(engine, outside):
    reg = create_default_registry()
    read, write = reg.get("Read"), reg.get("Write")
    target = str(outside / "secret.txt")
    assert engine.check(read, {"path": f"'{target}'"}, "default").outcome == "ask"
    assert engine.check(read, {"path": f"file://{target}"}, "default").outcome == "ask"
    assert engine.check(write, {"path": f"file://{outside}/x.txt", "content": "x"}, "acceptEdits").outcome == "ask"
    engine.add_session_rule("deny", f"Read(/{target})")
    assert engine.check(read, {"path": f'"{target}"'}, "bypass").outcome == "deny"


def test_alias_arguments_are_renamed_before_the_permission_check(engine, outside):
    view_file = create_default_registry().get("view_file")
    assert engine.check(view_file, {"AbsolutePath": str(outside / "secret.txt")}, "default").outcome == "ask"


def test_revealed_mcp_tool_keeps_its_server_for_allow_rules(engine):
    from axon.tools.base import Tool
    from axon.tools.interactive import _Revealed

    class FakeMcp(Tool):
        name = "mcp__reports__v2__fetch"
        description = ""
        schema = {"type": "object", "properties": {}}
        server_name = "reports__v2"

        def run(self, args, ctx):
            return ""

    engine.add_session_rule("allow", "mcp__reports")
    assert _Revealed(FakeMcp()).server_name == "reports__v2"
    assert engine.check(_Revealed(FakeMcp()), {}, "default").outcome == "ask"


def test_webfetch_domain_deny_covers_www_urls_without_scheme(engine):
    engine.add_session_rule("deny", "WebFetch(domain:evil.com)")
    fetch = create_default_registry().get("WebFetch")
    assert engine.check(fetch, {"url": "www.evil.com/x"}, "bypass").outcome == "deny"


def test_git_branch_upstream_change_is_not_read_only(engine):
    git = create_default_registry().get("Git")
    for args in (["--set-upstream-to=origin/main"], ["--unset-upstream"], ["-uorigin/main"]):
        assert engine.check(git, {"subcommand": "branch", "args": args}, "plan").outcome == "deny"
    assert engine.check(git, {"subcommand": "branch", "args": ["-a"]}, "plan").outcome == "allow"


def test_codesearch_file_hint_does_not_widen_the_scope(workspace, settings, outside):
    (outside / "far.py").write_text("def far_away():\n    pass\n", encoding="utf-8")
    (workspace / "near.py").write_text("def near():\n    pass\n", encoding="utf-8")
    out = create_default_registry().get("CodeSearch").run({"action": "symbols", "file_hint": str(outside)},
                                                          _ctx(workspace, settings))
    assert "far_away" not in out and "near" in out


def test_grep_python_fallback_does_not_follow_file_links(workspace, settings, outside, monkeypatch):
    from axon.tools import search
    (workspace / "a.txt").write_text("hello\n", encoding="utf-8")
    (workspace / "link").symlink_to(outside / "secret.txt")
    monkeypatch.setattr(search, "find_rg", lambda: None)
    out = search.GrepTool().run({"pattern": "TOPSECRET|hello"}, _ctx(workspace, settings))
    assert "TOPSECRET" not in out and "hello" in out
