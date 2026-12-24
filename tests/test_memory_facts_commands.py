"""Proposals, erasing for good, pins and the repository switch: in the terminal, and in the dashboard."""
from __future__ import annotations

import re
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from axon import storage
from axon.agent import auto_memory as am
from axon.commands.memory_cmds import handle_memory
from axon.features import dash_memory_extra as dx
from axon.features import memory_dream as md
from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.features import memory_hub as hub
from axon.features.dash_common import DashError
from axon.features.dash_js_memory_extra import JS_MEMORY_EXTRA
from axon.memory import extract, purge
from axon.memory import proposals as pr
from axon.memory import store as ms
from axon.memory.store import Who
from axon.providers.base import AssistantTurn, TextBlock, Usage
from tests.fakes import FakeProvider

CANARY = "zanzibar-quokka-7319"


@pytest.fixture(autouse=True)
def home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    h = isolate_user_home / ".axon"
    monkeypatch.setenv("AXON_HOME", str(h))
    monkeypatch.setenv("HOME", str(isolate_user_home))
    for k in ("AXON_AUTO_MEMORY_DIR", "AXON_MEMORY_STORE"):
        monkeypatch.delenv(k, raising=False)
    assert storage.axon_home().resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())        # erasing: only ever in a temporary home
    return h


@pytest.fixture()
def agent(workspace: Path) -> Any:
    return SimpleNamespace(workspace=workspace, settings=SimpleNamespace(workspace=workspace, auto_memory=True), session=None, reload_memory=lambda: None)


def store() -> ms.Store:
    st = ms.get()
    assert st is not None
    return st


def note(ws: Path, name: str, body: str, scope: str = "project", **kw: Any) -> None:
    mf.write_memory(ws, scope, name=name, body=body, **kw)


def texts(ws: Path) -> list[str]:
    st = store()
    st.sync(ws)
    return sorted(f["text"] for f in st.facts(st.visible(ws)))


def everywhere(home: Path, needle: str) -> list[str]:
    n = needle.lower().encode()
    return sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file() and (n in p.read_bytes().lower() or needle in p.name))


def dream(ws: Path, answer: str) -> md.Proposal:
    return md.dream(ws, FakeProvider([AssistantTurn([TextBlock(answer)], "end_turn", usage=Usage(input=10, output=10))]), "m")


def block(file: str, name: str, body: str) -> str:
    return f'<note file="{file}" type="project" name="{name}" description="d">{body}</note>'


# ─── dreams as single changes ───────────────────────────────────────────────

def test_a_dream_becomes_single_changes_and_makes_none_itself(workspace: Path) -> None:
    note(workspace, "Ops", "- The api port is 8080.\n- Deploys run from the heron box every Tuesday.\n- The wiki is on paper.", file="ops.md")
    before = texts(workspace)
    dream(workspace, block("ops.md", "Ops", "- The api port is 9090.\n- Deploys run from the heron box every Tuesday at noon.\n- Backups land in s3://vault."))
    st = store()
    assert sorted((p["op"], p["old_text"], p["new_text"]) for p in st.proposals(workspace)) == [
        ("add", "", "Backups land in s3://vault."),
        ("merge", "Deploys run from the heron box every Tuesday.", "Deploys run from the heron box every Tuesday at noon."),
        ("retire", "The wiki is on paper.", ""),
        ("supersede", "The api port is 8080.", "The api port is 9090.")]
    assert texts(workspace) == before
    by = {p["op"]: p["id"] for p in st.proposals(workspace)}
    pr.accept(st, workspace, by["supersede"])
    pr.accept(st, workspace, by["add"])
    pr.reject(st, workspace, by["retire"])
    assert texts(workspace) == ["Backups land in s3://vault.", "Deploys run from the heron box every Tuesday.", "The api port is 9090.", "The wiki is on paper."]
    assert [p["op"] for p in st.proposals(workspace)] == ["merge"]


def test_a_dream_cannot_bring_back_what_you_deleted(workspace: Path) -> None:
    note(workspace, "Ops", "- The api port is 8080.\n- Deploys go through the blue pipeline on heron.", file="ops.md")
    hub.forget(workspace, hub.forget_matches(workspace, "blue pipeline"))
    p = dream(workspace, block("ops.md", "Ops", "- The api port is 8080.\n- Deploys go through the blue pipeline on heron."))
    assert "blue pipeline" not in p.notes[0].body and store().proposals(workspace) == []


def test_a_stale_proposal_changes_nothing(workspace: Path) -> None:
    note(workspace, "Ops", "- The api port is 8080.", file="ops.md")
    dream(workspace, block("ops.md", "Ops", "- The api port is 9090."))
    note(workspace, "Ops", "- The api port is 7070.", file="ops.md")
    st = store()
    [p] = st.proposals(workspace)
    with pytest.raises(ValueError, match="out of date"):
        pr.accept(st, workspace, p["id"])
    assert texts(workspace) == ["The api port is 7070."] and st.proposals(workspace) == []


# ─── commands ───────────────────────────────────────────────────────────────

def test_a_contradiction_is_listed_and_accepted(workspace: Path, agent: Any, capsys: pytest.CaptureFixture[str]) -> None:
    note(workspace, "Port", "Our api port is 8080.")
    am.save_facts(workspace, extract.by_rules("Our api port is 9090."))
    handle_memory(agent, "proposals")
    out = capsys.readouterr().out
    assert "replace: Our api port is 8080. -> Our api port is 9090" in out and "you typed it" in out
    handle_memory(agent, "accept all")
    assert texts(workspace) == ["Our api port is 9090"]


def test_pin_and_repo_switch(workspace: Path, agent: Any, capsys: pytest.CaptureFixture[str]) -> None:
    note(workspace, "Port", "Our api port is 8080.")
    handle_memory(agent, "pin api port")
    st = store()
    assert st.facts(st.visible(workspace))[0]["pinned"] == 1
    handle_memory(agent, "repo off")
    assert not st.repo_on(workspace) and "not given to the model" in capsys.readouterr().out


def test_erase_asks_first(workspace: Path, agent: Any, capsys: pytest.CaptureFixture[str]) -> None:
    note(workspace, "Port", "Our api port is 8080.")
    handle_memory(agent, "forget api port --purge")                       # no terminal to ask in: nothing happens
    assert texts(workspace) == ["Our api port is 8080."] and "Nothing erased" in capsys.readouterr().out
    handle_memory(agent, "forget api port --purge --yes")
    out = capsys.readouterr().out
    assert texts(workspace) == [] and "Erased from memory" in out and "git history" in out


# ─── erasing ────────────────────────────────────────────────────────────────

def plant(ws: Path) -> None:
    """The canary in every place Axon keeps memory: first-use backup, history, trash, library, dream, proposal, log."""
    folder = mf.scope_dir(ws, "project")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "old.md").write_text(f"- The staging host is {CANARY}.\n- The web port is 3000.\n")
    st = store()
    st.sync(ws)
    note(ws, "Staging", "The staging host is heron-two.")                  # replaces it
    old = next(f for f in st.facts(st.visible(ws), status="superseded") if CANARY in f["text"])
    st.propose(ws, "add", new=f"The staging host is {CANARY}.", evidence="seen")
    notes = md.dreams_dir(ws) / "d1" / "notes"
    notes.mkdir(parents=True)
    (notes / "x.md").write_text(f"- The staging host is\n  {CANARY}.\n- Another line.\n")
    (notes.parent / "proposal.json").write_text('{"added": ["The staging host is ' + CANARY + '."]}')
    with st.db.tx() as c:
        c.execute("INSERT INTO retrieval_log(session, turn, fact_id, rank, score, why, tokens, ts) VALUES('s', 1, ?, 1, 1, ?, 5, 1)", (old["id"], CANARY))


def test_erase_leaves_no_byte_of_the_text_behind(workspace: Path, home: Path) -> None:
    plant(workspace)
    assert len(everywhere(home, CANARY)) >= 6
    st = store()
    [now] = [f["id"] for f in purge.matches(st, workspace, "heron-two")]                      # the chain leads to the canary
    rep = purge.erase(st, workspace, [now])
    assert rep.complete, rep
    assert (rep.facts, rep.remains) == (2, [])
    assert everywhere(home, CANARY) == [] and everywhere(home, "heron-two") == []
    assert texts(workspace) == ["The web port is 3000."]
    assert (md.dreams_dir(workspace) / "d1" / "notes" / "x.md").read_text().endswith("- Another line.\n")
    assert st.decide(workspace, "project", f"The staging host is {CANARY}.", Who("said", 0.7, "auto-capture")).action == "blocked"


def test_erase_never_removes_another_note_with_a_similar_name(workspace: Path) -> None:
    note(workspace, "Use tabs", "Use tabs always.")
    note(workspace, "Use tabs in the makefile", "The makefile needs tab characters.")
    note(workspace, "Kept", "Never use tabs always and everywhere at once.")
    st = store()
    [f] = [f for f in purge.matches(st, workspace, "Use tabs always") if f["text"] == "Use tabs always."]
    rep = purge.erase(st, workspace, [f["id"]])
    assert texts(workspace) == ["Never use tabs always and everywhere at once.", "The makefile needs tab characters."]
    assert rep.longer == ["kept.md"] and "part of another statement" in "\n".join(rep.lines())
    assert {m.file for m in mf.list_memories(workspace, ("project",))} == {"use-tabs-in-the-makefile.md", "kept.md"}


def test_erase_cannot_reach_another_project(workspace: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    note(other, "Port", "Our api port is 8080.")
    note(workspace, "Port", "Our api port is 8080.")
    st = store()
    theirs = next(f["id"] for f in st.facts(st.visible(other)))
    assert purge.erase(st, workspace, [theirs]).facts == 0
    mine = next(f["id"] for f in st.facts(st.visible(workspace)))
    assert purge.erase(st, workspace, [mine]).facts == 1
    assert texts(other) == ["Our api port is 8080."] and len(mh.versions(other, mh.note_key("project", "port.md"))) == 1


def test_erase_says_so_when_the_log_could_not_be_emptied(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    note(workspace, "Port", "The api port is 9090.")
    st = store()
    [f] = purge.matches(st, workspace, "api port")
    scrub = st.db.scrub
    monkeypatch.setattr(st.db, "scrub", lambda wait_s=0.2: scrub(0.2))
    reader = sqlite3.connect(ms.path())
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM facts").fetchall()
    try:
        rep = purge.erase(st, workspace, [f["id"]])
    finally:
        reader.close()
    assert not rep.complete and "Not finished" in "\n".join(rep.lines())
    assert scrub()


def test_erase_names_the_chats_that_still_hold_the_text(workspace: Path) -> None:
    note(workspace, "Port", "The api port is 9090.")
    chat = storage.project_dir(workspace) / "sessions" / "s1.jsonl"
    chat.parent.mkdir(parents=True, exist_ok=True)
    chat.write_text('{"text": "The api port is 9090."}\n')
    st = store()
    rep = purge.erase(st, workspace, [f["id"] for f in purge.matches(st, workspace, "api port")])
    assert [Path(p).name for p in rep.remains] == ["s1.jsonl"] and "9090" in chat.read_text()


# ─── dashboard ──────────────────────────────────────────────────────────────

def test_the_dashboard_lists_decides_and_erases(workspace: Path) -> None:
    srv: Any = SimpleNamespace(workspace=workspace, all_runtimes=lambda: [])
    note(workspace, "Port", "Our api port is 8080.")
    am.save_facts(workspace, extract.by_rules("Our api port is 9090."))
    [p] = dx.get(srv, "/api/manage/memory/proposals", {})["proposals"]                       # type: ignore[index]
    assert p["text"].startswith("replace: ")
    assert dx.post(srv, "/api/manage/memory/proposals/decide", {"id": p["id"], "accept": True})["ok"]        # type: ignore[index]
    with pytest.raises(DashError):
        dx.post(srv, "/api/manage/memory/proposals/decide", {"id": p["id"], "accept": True})
    found = dx.post(srv, "/api/manage/memory/erase", {"text": "api port"})
    assert found and len(found["facts"]) == 2 and texts(workspace) == ["Our api port is 9090"]                # looked, not erased
    assert dx.post(srv, "/api/manage/memory/erase", {"ids": [f["id"] for f in found["facts"]], "confirm": True})["ok"]      # type: ignore[index]
    assert texts(workspace) == []


def test_the_client_script_parses_and_uses_the_routes(tmp_path: Path) -> None:
    for route in ("proposals", "proposals/decide", "erase"):
        assert f"/api/manage/memory/{route}'" in JS_MEMORY_EXTRA
    import shutil
    node = shutil.which("node")
    if node is None:
        assert len(re.findall(r"\{", JS_MEMORY_EXTRA)) == len(re.findall(r"\}", JS_MEMORY_EXTRA))
        return
    f = tmp_path / "x.js"
    f.write_text(JS_MEMORY_EXTRA)
    assert subprocess.run([node, "--check", str(f)], capture_output=True, text=True, timeout=30).stderr == ""
