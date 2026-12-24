"""What an independent review of the memory store found. The rule behind all of it: when unsure, keep the note and say so."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from axon import storage
from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.features import memory_hub as hub
from axon.memory import edit, importer, purge
from axon.memory import store as ms
from axon.memory import text as tx
from axon.memory.store import Who

SRC = Path(mf.__file__).parents[2]


@pytest.fixture(autouse=True)
def home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    monkeypatch.setenv("AXON_HOME", str(isolate_user_home / ".axon"))
    monkeypatch.setenv("HOME", str(isolate_user_home))
    monkeypatch.delenv("AXON_AUTO_MEMORY_DIR", raising=False)
    monkeypatch.delenv("AXON_MEMORY_STORE", raising=False)
    assert storage.axon_home().resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())        # never a real home
    return isolate_user_home / ".axon"


def store() -> ms.Store:
    st = ms.get()
    assert st is not None
    return st


def note(ws: Path, name: str, body: str, scope: str = "project", **kw: Any) -> mf.WriteResult:
    return mf.write_memory(ws, scope, name=name, body=body, **kw)


def facts(ws: Path, status: str = "active") -> list[Any]:
    st = store()
    st.sync(ws)
    return st.facts(st.visible(ws), status=status)


def texts(ws: Path, status: str = "active") -> list[str]:
    return sorted(f["text"] for f in facts(ws, status))


def folder(ws: Path, scope: str = "project") -> Path:
    d = mf.scope_dir(ws, scope)
    d.mkdir(parents=True, exist_ok=True)
    return d


def erase(ws: Path, text: str) -> purge.Report:
    st = store()
    found = [f["id"] for f in facts(ws) + facts(ws, "retired") if f["text"] == text]
    assert found, text
    return purge.erase(st, ws, found)


# ─── erasing takes whole statements, of this one scope ──────────────────────

def test_erase_leaves_the_backups_of_other_projects_alone(tmp_path: Path) -> None:
    line = "- Staging runs on hetzner\n"
    spaces = [tmp_path / f"p{i}" for i in range(12)]
    for ws in spaces:
        ws.mkdir()
        (folder(ws) / "staging-runs-on-hetzner.md").write_text(line)
        store().sync(ws)
    ids = [store().note_scope(ws, "project") for ws in spaces]
    assert ids[0] == 1 and {10, 11, 12} <= set(ids)
    erase(spaces[0], "Staging runs on hetzner")
    left = {sid: [p for d in importer.backup_root().glob(f"*-project-{sid}") for p in d.glob("staging*.md") if p.read_text() == line] for sid in ids}
    assert left[1] == [] and all(left[sid] for sid in ids[1:])


def test_erase_does_not_cut_words_out_of_another_statement(workspace: Path, home: Path) -> None:
    long = "Use uv for installs but pin it with --frozen in CI"
    note(workspace, "Install", f"- {long}")
    note(workspace, "Install", f"- {long}\n- Keep the lock file")                         # there is an older version of it now
    note(workspace, "Tooling", "- Use uv\n- Never use uvloop")
    before = {p: p.read_text() for p in home.rglob("*install.md*") if p.is_file()}
    assert len(before) >= 3
    rep = erase(workspace, "Use uv")
    assert {p: p.read_text() for p in before} == before
    assert "install.md" in rep.longer and rep.near and "left alone" in "\n".join(rep.lines())
    assert texts(workspace) == ["Keep the lock file", "Never use uvloop", long]
    [f] = [f for f in facts(workspace) if f["text"] == long]
    assert [v["text"] for v in store().versions(f["id"], store().visible(workspace))] == [long]


def test_erase_takes_a_shortened_copy_only_when_it_is_the_beginning_of_the_statement(workspace: Path) -> None:
    gone = "Never push to production without asking me first, " + "and wait for the answer of the whole team, " * 4 + "please"
    note(workspace, "One", f"- {gone}\n- Something else", description=gone)
    note(workspace, "Two", "- Never push to staging-frankfurt while Mara is on call", description="Never push to staging-frankfurt\u2026")
    index = folder(workspace) / mf.INDEX
    assert index.read_text().count("\u2026") == 2
    erase(workspace, gone)
    assert "without asking" not in index.read_text() and "Never push to staging-frankfurt\u2026" in index.read_text()
    assert "Never push to staging-frankfurt\u2026" in (folder(workspace) / "two.md").read_text().split("---")[1]


def test_erase_keeps_the_other_statements_of_a_note_named_like_the_erased_one(workspace: Path) -> None:
    note(workspace, "Deploy with make ship", "- Deploy with make ship\n- The CDN is Bunny")
    note(workspace, "Deploy with make ship", "- Deploy with make ship\n- The CDN is Bunny\n- The region is Oslo")
    history = mh.versions(workspace, mh.note_key("project", "deploy-with-make-ship.md"))
    copies = [p for p in storage.project_dir(workspace).rglob("*") if p.is_file() and "The CDN is Bunny" in p.read_text(errors="replace") and p.suffix == ".md"]
    rep = erase(workspace, "Deploy with make ship")
    assert all(p.exists() and "The CDN is Bunny" in p.read_text() and "- Deploy with make ship" not in p.read_text() for p in copies)
    now = mh.versions(workspace, mh.note_key("project", "deploy-with-make-ship.md"))
    assert len(now) >= len(history) and all("The CDN is Bunny" in (v.text or "") for v in now)
    assert any("name still says it" in x for x in rep.failed)


def test_erasing_a_line_of_an_instruction_file_takes_that_line_only(workspace: Path) -> None:
    (workspace / "AXON.md").write_text("# Rules\n- pip\n- Install with pip and never sudo pip\n")
    note(workspace, "Install", "- Install with pip and never sudo pip")
    note(workspace, "Install", "- Install with pip and never sudo pip\n- More")
    copies = {p: p.read_text() for p in storage.project_dir(workspace).rglob("*.md") if p.is_file()}
    hits = [h for h in hub.forget_matches(workspace, "pip") if h["key"] in hub.FILE_KEYS]
    assert [h["line"] for h in hits] == ["- pip"]                                          # the whole line was asked for
    hub.forget(workspace, hits)
    purge.erase(store(), workspace, [], ["pip"])
    assert (workspace / "AXON.md").read_text() == "# Rules\n- Install with pip and never sudo pip\n"
    assert {p: p.read_text() for p in copies} == copies


# ─── signs that carry meaning ───────────────────────────────────────────────

ALMOST = [("Driver code is C", "Driver code is C++"), ("Driver code is C++", "Driver code is C#"), ("Offset is 1", "Offset is -1"), ("\U0001f680", "\U0001f525"),
          ("a < b", "a > b"), ("\u0c2e\u0c3f\u0c30\u0c2a", "\u0c2e\u0c40\u0c30\u0c2a"), ("\u0915\u093f\u0932", "\u0915\u0940\u0932"), ("Use .env", "Use env")]


@pytest.mark.parametrize(("one", "other"), ALMOST)
def test_forgetting_or_erasing_one_keeps_the_almost_equal_other(workspace: Path, one: str, other: str) -> None:
    for how in ("forget", "erase"):
        note(workspace, "L", f"- {one}\n- {other}\n- keep")
        if how == "forget":
            edit.change(workspace, "project", "l.md", drop=[one])
        else:
            erase(workspace, one)
        assert texts(workspace) == sorted([other, "keep"]), how
        assert not store().buried(workspace, other) and store().buried(workspace, one)
        assert store().decide(workspace, "project", other + " ", Who("said", 0.7, "auto-capture")).action == "known"


def test_a_statement_with_another_sign_is_new(workspace: Path) -> None:
    note(workspace, "L", "- We write C")
    assert store().decide(workspace, "project", "We write C++", Who("said", 0.7, "auto-capture")).action == "add"
    assert tx.norm("Caf\u0065\u0301  Rules") == tx.norm("caf\u00e9 rules")


# ─── both can be true ───────────────────────────────────────────────────────

BOTH = [("The frontend test command is `npm test`", "The backend test command is `pytest -q`"),
        ("The API runs on port 3000 locally", "The API runs on port 80 in production"),
        ("The build command is `make ios` on macOS", "The build command is `make linux` on Linux"),
        ("The default branch is main", "The default branch is develop in the docs repo"),
        ("Always run migrations before deploy", "Never run migrations before deploy on Fridays"),
        ("Never deploy on Fridays", "Never deploy"), ("The API is hosted on Fly.io in the EU", "The API is hosted on Render in the US")]


@pytest.mark.parametrize(("old", "new"), [*BOTH, *((b, a) for a, b in BOTH)])
def test_statements_that_can_both_be_true_stay_side_by_side(workspace: Path, old: str, new: str) -> None:
    note(workspace, "Old", f"- {old}")
    assert store().decide(workspace, "project", new, Who("said", 0.7, "auto-capture")).action == "add"
    assert note(workspace, "New", f"- {new}").replaced == []
    assert texts(workspace) == sorted([old, new])


@pytest.mark.parametrize(("old", "new"), [("The API runs on port 3000 locally", "The API runs on port 3001 locally"), ("The frontend test command is `npm test`", "The frontend test command is `vitest`"),
                                          ("Never deploy on Fridays", "Always deploy on Fridays"), ("Indent with tabs", "Indent with spaces, not tabs")])
def test_a_correction_of_the_same_thing_still_replaces_it(workspace: Path, old: str, new: str) -> None:
    note(workspace, "Old", f"- {old}")
    assert note(workspace, "New", f"- {new}").replaced == [old] and texts(workspace) == [new]
