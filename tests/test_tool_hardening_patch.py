"""AG12: Patch applies every section, or leaves every file as it was, under the same lock as Edit and Write."""
from __future__ import annotations

import threading

import pytest

from axon.agent.state import FileState, TodoState, path_lock
from axon.config import Settings
from axon.errors import ToolError
from axon.tools import patch as patch_mod
from axon.tools.base import ToolContext


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))


def _file(ctx, name, text):
    p = ctx.workspace / name
    p.write_text(text)
    ctx.file_state.record_read(p)
    return p


def _section(name, old, new, at=1):
    return f"--- a/{name}\n+++ b/{name}\n@@ -{at} +{at} @@\n-{old}\n+{new}\n"


def _run(ctx, text):
    return patch_mod.PatchTool().run({"patch": text}, ctx)


def test_two_sections_for_one_file_both_land(ctx):
    a = _file(ctx, "a.txt", "one\ntwo\nthree\n")
    out = _run(ctx, _section("a.txt", "one", "ONE") + _section("a.txt", "three", "THREE", 3))
    assert a.read_text() == "ONE\ntwo\nTHREE\n"
    assert out.count("patched a.txt") == 1 and "2 hunks" in out


def test_second_section_that_does_not_apply_writes_nothing(ctx):
    a = _file(ctx, "a.txt", "one\n")
    with pytest.raises(ToolError):
        _run(ctx, _section("a.txt", "one", "ONE") + _section("a.txt", "one", "uno"))
    assert a.read_text() == "one\n"


@pytest.mark.parametrize("boom", [OSError("disk full"), KeyboardInterrupt()])
def test_a_failed_write_restores_every_file(ctx, monkeypatch, boom):
    a = _file(ctx, "a.txt", "one\n")
    b = _file(ctx, "b.txt", "two\n")
    gone = _file(ctx, "gone.txt", "bye\n")
    real = patch_mod.atomic_write_text

    def write(p, *args, **kwargs):
        if p.name == "b.txt":
            raise boom
        real(p, *args, **kwargs)

    monkeypatch.setattr(patch_mod, "atomic_write_text", write)
    text = ("--- /dev/null\n+++ b/sub/new.txt\n@@ -0,0 +1 @@\n+hi\n"
            "--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n"
            + _section("a.txt", "one", "ONE") + _section("b.txt", "two", "TWO"))
    with pytest.raises(ToolError if isinstance(boom, OSError) else KeyboardInterrupt) as err:
        _run(ctx, text)
    assert (a.read_text(), b.read_text(), gone.read_text()) == ("one\n", "two\n", "bye\n")
    assert not (ctx.workspace / "sub").exists()
    if isinstance(boom, OSError):
        assert "No files were changed" in str(err.value)
    monkeypatch.setattr(patch_mod, "atomic_write_text", real)
    _run(ctx, _section("a.txt", "one", "ONE"))     # the restored file still counts as read
    assert a.read_text() == "ONE\n"


def test_patch_waits_for_the_lock_edit_and_write_hold(ctx):
    a = _file(ctx, "a.txt", "one\n")
    worker = threading.Thread(target=_run, args=(ctx, _section("a.txt", "one", "ONE")))
    with path_lock(a):
        worker.start()
        worker.join(0.3)
        assert worker.is_alive() and a.read_text() == "one\n"
    worker.join(5)
    assert a.read_text() == "ONE\n"
