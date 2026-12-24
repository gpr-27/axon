"""Edit forgives quote style and trailing whitespace only for one single place, and never guesses."""
from __future__ import annotations

import pytest

from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.errors import ToolError
from axon.tools.base import ToolContext
from axon.tools.fs_write import EditTool, MultiEditTool


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))


def _file(ctx, text):
    p = ctx.workspace / "f.txt"
    p.write_bytes(text.encode("utf-8"))
    ctx.file_state.record_read(p)
    return p


def _edit(ctx, old, new, **kw):
    return EditTool().run({"path": "f.txt", "old_string": old, "new_string": new, **kw}, ctx)


def _text(p):
    return p.read_bytes().decode("utf-8")


def test_curly_quotes_match_and_untouched_lines_keep_theirs(ctx):
    p = _file(ctx, "a = \u201cone\u201d\nb = 1\nc = \u2018three\u2019\n")
    out = _edit(ctx, 'a = "one"\nb = 1\nc = \'three\'', 'a = "one"\nb = 2\nc = \'three\'')
    assert _text(p) == "a = \u201cone\u201d\nb = 2\nc = \u2018three\u2019\n"
    assert "did not match exactly" in out


@pytest.mark.parametrize("text, old, new, expected", [
    ("x = 1   \ny = 2\t\nz\n", "x = 1\ny = 2\n", "x = 3\ny = 4\n", "x = 3\ny = 4\nz\n"),
    ("x = 1   \r\ny = 2\r\n", "x = 1\ny = 2", "x = 3\ny = 2", "x = 3\r\ny = 2\r\n"),
    ("keep\nfoo  \nbar\n", "foo", "baz", "keep\nbaz  \nbar\n"),      # exact match: unchanged behaviour
])
def test_trailing_whitespace(ctx, text, old, new, expected):
    p = _file(ctx, text)
    _edit(ctx, old, new)
    assert _text(p) == expected


@pytest.mark.parametrize("replace_all", [False, True])
def test_two_loose_matches_are_refused(ctx, replace_all):
    text = "say \u201chi\u201d\nsay \u201chi\u201d\n"
    p = _file(ctx, text)
    with pytest.raises(ToolError, match="matches 2 places"):
        _edit(ctx, 'say "hi"', "say bye", replace_all=replace_all)
    assert _text(p) == text


@pytest.mark.parametrize("old, new", [
    ("value = 1", "value = 200"),
    ("import os\n", "import os\nimport sys\n"),     # old is still there: a second run must not add the line again
    ("def run():", "@cached\ndef run():"),
])
def test_a_repeated_edit_is_refused_and_says_where_the_new_text_is(ctx, old, new):
    p = _file(ctx, "import os\nvalue = 1\ndef run():\n    pass\n")
    _edit(ctx, old, new)
    after = _text(p)
    with pytest.raises(ToolError, match="already present at line"):
        _edit(ctx, old, new)
    assert _text(p) == after


def test_adding_a_blank_line_or_a_bracket_still_works(ctx):
    p = _file(ctx, "f(a\nx\n")
    _edit(ctx, "f(a", "f(a)")
    _edit(ctx, "x", "x\n")
    assert _text(p) == "f(a)\nx\n\n"


def test_a_miss_shows_the_closest_lines(ctx):
    _file(ctx, "def alpha():\n    return 1\n\ndef beta(value):\n    return value\n")
    with pytest.raises(ToolError) as err:
        _edit(ctx, "def beta(values):\n    return values", "x")
    assert "Closest lines" in str(err.value) and "4| def beta(value):" in str(err.value)


def test_multiedit_uses_the_same_rules(ctx):
    p = _file(ctx, "a = \u201c1\u201d\nb\n")
    out = MultiEditTool().run({"path": "f.txt", "edits": [{"old_string": 'a = "1"', "new_string": "a = 2"}]}, ctx)
    assert _text(p) == "a = 2\nb\n" and "did not match exactly" in out


@pytest.mark.parametrize("text, old, new", [
    ("def a():\n    setup()\n    log_secret()\n", "    setup()\n  log_secret()\n", "    setup()\n"),
    ("def a():\n    return 0\ndef b():\n    return None\n", "    return O\n", "    return None\n"),
])
def test_a_miss_never_claims_the_edit_was_made(ctx, text, old, new):
    p = _file(ctx, text)
    with pytest.raises(ToolError) as err:
        _edit(ctx, old, new)
    assert "was not found" in str(err.value) and "read the file to check" in str(err.value)
    assert "applied" not in str(err.value) and _text(p) == text


def test_curly_quotes_from_the_model_are_written_in_the_files_straight_ones(ctx):
    p = _file(ctx, 'x = "a"\n')
    _edit(ctx, "x = \u201ca\u201d", "x = \u201cb\u201d")
    assert _text(p) == 'x = "b"\n'


def test_new_quotes_where_the_file_has_curly_ones_are_refused(ctx):
    text = 's = "he said \u201chi\u201d"\n'
    p = _file(ctx, text)
    with pytest.raises(ToolError, match="curly quotes"):
        _edit(ctx, 's = "he said "hi""', 's = "he said "bye""')
    assert _text(p) == text
