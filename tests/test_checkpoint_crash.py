"""RT-07: the original of a file is on disk before a tool changes it, so /rewind works after a crash in mid-turn."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from axon import storage
from axon.features import checkpoint_view as cv
from axon.session import checkpoint
from axon.session.checkpoint import INTERRUPTED_LABEL, CheckpointManager
from axon.session.children import this_process

BINARY = bytes(range(256)) * 40
BIG = 21 * 1024 * 1024
VICTIM = """
import sys, time
from pathlib import Path
from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.session.checkpoint import CheckpointManager
from axon.tools import create_default_registry
from axon.tools.base import ToolContext, capture_checkpoint
ws = Path(sys.argv[1])
cp = CheckpointManager(ws, "crash")
ctx = ToolContext(workspace=ws, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=ws), checkpoints=cp)
run = lambda name, **a: create_default_registry().get(name).run(a, ctx)
run("Read", path="a.txt")
run("Edit", path="a.txt", old_string="one", new_string="two")
run("Edit", path="a.txt", old_string="two", new_string="three")
run("Write", path="sub/new.txt", content="made by the agent")
for name, data in (("pic.bin", b"changed"), ("big.bin", b"small now"), ("tool.sh", None)):
    capture_checkpoint(ctx, ws / name)
    (ws / name).unlink() if data is None else (ws / name).write_bytes(data)
print("edited", flush=True)
time.sleep(60)
"""


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _folder(ws: Path, sid: str) -> Path:
    return storage.session_dir(ws, sid, create=False) / "checkpoints"


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL")
def test_every_kind_of_edit_is_restored_after_sigkill_in_mid_turn(home, workspace):
    big = os.urandom(1024) * (BIG // 1024)
    (workspace / "a.txt").write_bytes(b"one\r\n")
    (workspace / "pic.bin").write_bytes(BINARY)
    (workspace / "big.bin").write_bytes(big)
    (workspace / "tool.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (workspace / "tool.sh").chmod(0o755)
    before = time.time()
    proc = subprocess.Popen([sys.executable, "-c", VICTIM, str(workspace)], stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "HOME": str(home), "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "edited"
    finally:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
    assert (workspace / "a.txt").read_bytes() == b"three\r\n"

    cp = CheckpointManager(workspace, "crash")
    assert [(s.label, s.interrupted) for s in cp.list_snapshots()] == [(INTERRUPTED_LABEL, True)]
    assert cv.timeline(cp, None, workspace)[0]["file_count"] == 5
    cp.rewind_to(before)
    assert (workspace / "a.txt").read_bytes() == b"one\r\n"
    assert (workspace / "pic.bin").read_bytes() == BINARY
    assert (workspace / "big.bin").read_bytes() == big
    assert not (workspace / "sub" / "new.txt").exists()
    assert os.access(workspace / "tool.sh", os.X_OK)
    # what the rewind replaced is kept too, and the undone snapshot is not offered again
    kept = dict(cp.load_archived())
    current = next(s for name, s in kept.items() if name.endswith("-current"))
    assert current.files[(workspace / "a.txt").resolve()] == b"three\r\n"
    assert CheckpointManager(workspace, "crash").list_snapshots() == []


def test_snapshot_is_open_during_the_turn_and_closed_after_it(home, workspace):
    f = workspace / "a.txt"
    f.write_text("1", encoding="utf-8")
    cp = CheckpointManager(workspace, "s")
    cp.capture_before_edit(f)
    manifest = _folder(workspace, "s") / "1" / "manifest.json"
    assert json.loads(manifest.read_text())["open"] is True
    f.write_text("2", encoding="utf-8")
    cp.commit_turn_snapshot(7)
    meta = json.loads(manifest.read_text())
    assert "open" not in meta and meta["turn_id"] == 7 and len(meta["after"]) == 1
    assert not CheckpointManager(workspace, "s").history[0].interrupted
    assert [p.name for p in manifest.parent.iterdir() if p.suffix == ".tmp"] == []


def test_folders_written_by_older_versions_stay_readable(home, workspace):
    d = _folder(workspace, "old") / "3"
    d.mkdir(parents=True)
    a, b = workspace.resolve() / "a.txt", workspace.resolve() / "b.txt"
    (d / "1.bin").write_bytes(b"old")
    (d / "manifest.json").write_text(json.dumps({"turn_id": 3, "timestamp": 5.0, "label": "x", "skipped": [], "files": [
        {"path": str(a), "existed": False}, {"path": str(b), "existed": True}]}), encoding="utf-8")
    a.write_text("new", encoding="utf-8")
    cp = CheckpointManager(workspace, "old")
    assert dict(cp.history[0].files) == {a: None, b: b"old"}
    cp.capture_before_edit(a)
    cp.commit_turn_snapshot()
    assert (_folder(workspace, "old") / "4").is_dir()       # numbering goes on after the old folders
    cp.rewind(2)
    assert b.read_bytes() == b"old" and not a.exists()


def test_the_open_turn_of_another_running_axon_is_left_alone(home, workspace):
    f = workspace / "a.txt"
    f.write_text("1", encoding="utf-8")
    CheckpointManager(workspace, "s").capture_before_edit(f)
    manifest = _folder(workspace, "s") / "1" / "manifest.json"
    meta = json.loads(manifest.read_text())
    from axon.session.children import process_info
    parent = process_info(os.getppid())
    assert parent is not None
    manifest.write_text(json.dumps({**meta, "pid": parent.pid, "pid_started": parent.started}))
    assert CheckpointManager(workspace, "s").list_snapshots() == []
    manifest.write_text(json.dumps({**meta, "pid": parent.pid, "pid_started": "another process had this pid"}))
    assert len(CheckpointManager(workspace, "s").list_snapshots()) == 1
    assert this_process()[1]


def test_parallel_captures_share_one_snapshot(home, workspace):
    files = [workspace / f"f{i}.txt" for i in range(24)]
    for f in files:
        f.write_text(f.name, encoding="utf-8")
    cp = CheckpointManager(workspace, "s")

    def edit(f: Path) -> None:
        cp.capture_before_edit(f)
        f.write_text("changed", encoding="utf-8")
    threads = [threading.Thread(target=edit, args=(f,)) for f in files * 2]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    again = CheckpointManager(workspace, "s")
    assert len(again.history) == 1 and len(again.history[0].files) == 24
    again.rewind()
    assert all(f.read_text(encoding="utf-8") == f.name for f in files)


def test_edits_stay_with_the_session_they_were_made_in(home, workspace):
    f, g = workspace / "a.txt", workspace / "b.txt"
    cp = CheckpointManager(workspace)
    cp.capture_before_edit(f)                   # no session yet: joins the first one
    cp.set_session("one")
    assert (_folder(workspace, "one") / "1" / "manifest.json").is_file()
    cp.set_session("two")
    assert cp.list_snapshots() == []
    cp.capture_before_edit(g)
    cp.clear()
    assert [list(CheckpointManager(workspace, s).history[0].files) for s in ("one", "two")] == [[f.resolve()], [g.resolve()]]


def test_a_capture_without_a_change_leaves_no_snapshot(home, workspace):
    f = workspace / "a.txt"
    f.write_text("1", encoding="utf-8")
    cp = CheckpointManager(workspace, "s")
    cp.capture_before_edit(f)
    cp.discard(f)
    assert list(_folder(workspace, "s").iterdir()) == []
    cp.capture_before_edit(f)
    cp._pending_files.pop(f.resolve(), None)    # how checkpoint_view.restore drops a file it could not write
    assert cp.commit_turn_snapshot() is None and list(_folder(workspace, "s").iterdir()) == []


def test_a_failed_write_keeps_the_original_in_memory_and_is_retried(home, workspace, monkeypatch):
    f = workspace / "a.txt"
    f.write_text("1", encoding="utf-8")
    cp = CheckpointManager(workspace, "s")
    real = checkpoint._write_blob

    def full_disk(*_a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(checkpoint, "_write_blob", full_disk)
    cp.capture_before_edit(f)
    f.write_text("2", encoding="utf-8")
    monkeypatch.setattr(checkpoint, "_write_blob", real)
    cp.commit_turn_snapshot()
    CheckpointManager(workspace, "s").rewind()
    assert f.read_text(encoding="utf-8") == "1"


def test_too_large_to_copy_is_reported(home, workspace, monkeypatch):
    monkeypatch.setattr(checkpoint, "MAX_SNAPSHOT_BYTES", 10)
    monkeypatch.setattr(checkpoint, "MAX_STORED_BYTES", 100)
    f = workspace / "a.bin"
    f.write_bytes(b"x" * 101)
    cp = CheckpointManager(workspace, "s")
    cp.capture_before_edit(f)
    cp.commit_turn_snapshot()
    assert any("Skipped a.bin" in line for line in CheckpointManager(workspace, "s").rewind())


def test_two_rewinds_in_one_second_keep_both_archives(home, workspace):
    f = workspace / "a.txt"
    cp = CheckpointManager(workspace, "s")
    for text in ("1", "2"):
        cp.capture_before_edit(f)
        f.write_text(text, encoding="utf-8")
        cp.commit_turn_snapshot()
        cp.rewind()
    kept = [s.files[f.resolve()] for name, s in cp.load_archived() if "-current" in name]
    assert sorted(b for b in kept if b) == [b"1", b"2"]
