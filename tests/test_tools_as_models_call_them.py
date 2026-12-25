"""The file and search tools with the calls models really send: near misses must work, or say how to fix them."""
import types
import unicodedata

import pytest

import axon.tools.search as search
from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.permissions import PermissionEngine
from axon.tools import create_default_registry
from axon.tools.base import ToolContext, ToolError
from axon.tools.registry import check_args

REG = create_default_registry()


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))


@pytest.fixture(params=["ripgrep", "python"])
def engine_kind(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(search, "find_rg", lambda: None)
    elif not search.find_rg():
        pytest.skip("ripgrep is not installed")


def call(ctx, tool, **args):
    t = REG.get(tool)
    return t.run(check_args(t, args, tool), ctx)


def fails(ctx, tool, **args):
    with pytest.raises(ToolError) as e:
        call(ctx, tool, **args)
    return str(e.value)


def test_a_missing_path_says_what_to_try(ctx, tmp_path):
    (tmp_path / "end ").write_text("x")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "tool.py").write_text("x")
    assert "'end /'" in fails(ctx, "Read", path="end ")
    assert "src/tool.py" in fails(ctx, "Read", path="lib/tool.py")
    assert str(tmp_path) in fails(ctx, "Read", path="zz.py")


def test_edit_in_a_file_that_mixes_line_endings(ctx, tmp_path):
    f = tmp_path / "m.txt"
    f.write_bytes(b"one\r\ntwo\r\nthree\nfour\n")
    call(ctx, "Read", path="m.txt")
    call(ctx, "Edit", path="m.txt", old_string="one\ntwo\nthree", new_string="ONE\nTWO\nTHREE")
    assert f.read_bytes() == b"ONE\r\nTWO\r\nTHREE\nfour\n"


def test_edit_names_the_difference(ctx, tmp_path):
    (tmp_path / "a.py").write_text("def f():\n\treturn 1\n")
    call(ctx, "Read", path="a.py")
    message = fails(ctx, "Edit", path="a.py", old_string="def f():\n    return 1", new_string="x")
    assert "line 2" in message and r"'\treturn 1'" in message
    assert "escaped" in fails(ctx, "Edit", path="a.py", old_string="def f():\\n", new_string="x")
    assert "use Write" in fails(ctx, "Edit", path="a.py", old_string="", new_string="x")


def test_write_below_a_file_is_a_plain_error(ctx, tmp_path):
    (tmp_path / "f").write_text("x")
    assert "part of the path is a file" in fails(ctx, "Write", path="f/q", content="x")


def test_a_list_sent_as_text(ctx, tmp_path):
    assert "(1 items)" in call(ctx, "TodoWrite", todos='[{"content": "a", "status": "done"}]')
    (tmp_path / "a").write_text("x")
    call(ctx, "Read", path="a")
    # a tool that asks first: the person would approve something else than what runs
    assert "JSON list itself" in fails(ctx, "MultiEdit", path="a", edits='[{"old_string": "x", "new_string": "y"}]')
    assert "must be a list" in fails(ctx, "Git", subcommand="push", args='["origin"]')


def test_patch_in_the_begin_patch_form(ctx, tmp_path):
    (tmp_path / "b.py").write_text("def f():\n    x = 1\n\ndef g():\n    x = 1\n")
    call(ctx, "Read", path="b.py")
    call(ctx, "Patch", patch="*** Begin Patch\n*** Update File: b.py\n@@ def g():\n-    x = 1\n+    x = 2\n*** Add File: n/new.txt\n+hello\n*** End Patch")
    assert (tmp_path / "b.py").read_text() == "def f():\n    x = 1\n\ndef g():\n    x = 2\n"
    assert (tmp_path / "n" / "new.txt").read_text() == "hello\n"
    engine = PermissionEngine(Settings(workspace=tmp_path, mode="bypass"))
    engine.add_session_rule("deny", "Edit(./.env)")
    assert engine.check(REG.get("Patch"), {"patch": "*** Begin Patch\n*** Update File: .env\n@@\n-a\n+b\n*** End Patch"}).outcome == "deny"


def test_glob_with_brackets_accents_and_bad_ranges(ctx, tmp_path, engine_kind):
    page = tmp_path / "app" / "[id]"
    page.mkdir(parents=True)
    (page / "page.tsx").write_text("x")
    (tmp_path / unicodedata.normalize("NFD", "résumé.md")).write_text("x")
    assert "page.tsx" in call(ctx, "Glob", pattern="app/[id]/*.tsx")
    assert "sum" in call(ctx, "Glob", pattern=unicodedata.normalize("NFC", "résumé.md"))
    assert "No files matched" in call(ctx, "Glob", pattern="[z-a]*")
    assert "'app/**'" in call(ctx, "Glob", pattern="app")


def test_grep_forgives_what_models_write(ctx, tmp_path, engine_kind):
    (tmp_path / "a.py").write_text("def foo(a):\n    pass\n")
    (tmp_path / "b.ts").write_text("foo\n")
    (tmp_path / "c.txt").write_bytes(b"foo\r\nend\r\n")
    assert "a.py:1:" in (out := call(ctx, "Grep", pattern="foo(")) and "plain text" in out
    assert "a.py:1:" in call(ctx, "Grep", pattern="(?<=def )foo")
    assert "c.txt:1:foo" in call(ctx, "Grep", pattern="foo$")
    assert "c.txt:2:end" in call(ctx, "Grep", pattern="foo\\nend")
    out = call(ctx, "Grep", pattern="foo", glob="*.py, *.ts")
    assert "a.py" in out and "b.ts" in out and "c.txt" not in out


@pytest.mark.parametrize("mode", ["content", "files_with_matches", "count"])
def test_grep_leaves_out_files_a_rule_keeps_from_being_read(ctx, tmp_path, engine_kind, mode):
    (tmp_path / ".env").write_text("KEY=1\n")
    (tmp_path / "a.txt").write_text("KEY=2\n")
    engine = PermissionEngine(Settings(workspace=tmp_path, mode="bypass"))
    ctx.agent = types.SimpleNamespace(permissions=engine)
    assert ".env" in call(ctx, "Grep", pattern="KEY", output_mode=mode)
    engine.add_session_rule("deny", "Read(./.env)")
    out = call(ctx, "Grep", pattern="KEY", output_mode=mode)
    assert "a.txt" in out and ".env" not in out and "1 file with matches left out" in out
