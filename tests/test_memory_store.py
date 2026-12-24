"""The memory database next to the Markdown notes: one step for both, outside edits taken in, first use, what replaces what."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from axon import storage
from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.features import memory_hub as hub
from axon.memory import db as mdb
from axon.memory import edit, importer
from axon.memory import store as ms
from axon.memory.store import Who

SRC = Path(mf.__file__).parents[2]


@pytest.fixture(autouse=True)
def _home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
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


def add(ws: Path, name: str, body: str, scope: str = "project", **kw: Any) -> mf.WriteResult:
    return mf.write_memory(ws, scope, name=name, body=body, **kw)


def texts(ws: Path, status: str = "active") -> list[str]:
    st = store()
    st.sync(ws)
    return sorted(f["text"] for f in st.facts(st.visible(ws), status=status))


def fact(ws: Path, text: str, status: str = "active") -> Any:
    st = store()
    return next(f for f in st.facts(st.visible(ws), status=status) if f["text"] == text)


# ─── one step for file and database ─────────────────────────────────────────

def run(code: str, *args: str) -> subprocess.Popen[str]:
    assert os.environ["AXON_HOME"].startswith(os.environ["HOME"])
    return subprocess.Popen([sys.executable, "-c", code, *args], env={**os.environ, "PYTHONPATH": str(SRC)},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_two_processes_lose_no_note_and_no_index_line(workspace: Path) -> None:
    code = ("import sys\nfrom pathlib import Path\nfrom axon.features import memory_files as mf\n"
            "for i in range(40): mf.write_memory(Path(sys.argv[1]), 'project', name=f'{sys.argv[2]} {i}', body=f'the {sys.argv[2]} number {i} is here')")
    ps = [run(code, str(workspace), n) for n in ("left", "right")]
    for p in ps:
        _out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
    folder = mf.scope_dir(workspace, "project")
    assert len(mf.memory_files(folder)) == 80
    assert len(mf.index_pointers(mf.index_path(workspace, "project"))) == 80
    assert len(texts(workspace)) == 80


CRASH = """
import os, sys
from pathlib import Path
from axon.features import memory_files as mf, memory_history as mh
from axon.memory import store as ms
ws, where = Path(sys.argv[1]), sys.argv[2]
def die(*a, **k): os._exit(9)
if where == 'before the file': mf._write_atomic = die
if where == 'after the file': mh.record = die
if where == 'after the history': mf.upsert_index = die
if where == 'before the commit': ms.Store._stamp = die
mf.write_memory(ws, 'project', name='Port', body='The api port is 9090.')
"""


@pytest.mark.parametrize("where", ["before the file", "after the file", "after the history", "before the commit"])
def test_a_crash_half_way_is_finished_by_the_next_writer(workspace: Path, where: str) -> None:
    add(workspace, "Other", "Use tabs in the Makefile.")
    p = run(CRASH, str(workspace), where)
    p.communicate(timeout=60)
    assert p.returncode == 9
    add(workspace, "Third", "The docs folder is generated.")
    assert mf.parse_memory(mf.scope_dir(workspace, "project") / "port.md", "project").body == "The api port is 9090."      # type: ignore[union-attr]
    assert "port.md" in {f for f, _line in mf.index_pointers(mf.index_path(workspace, "project"))}
    assert "The api port is 9090." in texts(workspace)
    assert [v.action for v in mh.versions(workspace, mh.note_key("project", "port.md"))] == ["created"]
    assert store().db.one("SELECT 1 FROM outbox") is None


def test_an_edit_made_after_the_crash_is_not_overwritten(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 7000.", who=Who("said", 0.7, "auto-capture"))    # over the person's own words an edit asks
    code = CRASH.replace("name='Port', body", "name='Port', file='port.md', body").replace("mf._write_atomic = die", "mf._finish_write = die")
    run(code, str(workspace), "before the file").communicate(timeout=60)
    path = mf.scope_dir(workspace, "project") / "port.md"
    path.write_text(path.read_text().replace("7000", "7777"))
    assert "The api port is 7777." in texts(workspace)
    assert "7777" in path.read_text()
    assert any("9090" in t.path.read_text() for t in mf.list_trash(workspace, "project"))                       # kept, not lost


def test_a_failed_write_leaves_file_and_database_as_they_were(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 7000.")

    def full(*a: Any, **k: Any) -> None:
        raise OSError(28, "No space left on device")
    with pytest.MonkeyPatch.context() as m, pytest.raises(OSError):
        m.setattr(mf, "_write_atomic", full)
        edit.change(workspace, "project", "port.md", replace={"The api port is 7000.": "The api port is 9090."})
    assert texts(workspace) == ["The api port is 7000."]
    assert store().db.one("SELECT 1 FROM outbox") is None


# ─── the Markdown stays the copy a person edits ─────────────────────────────

def test_an_edit_in_an_editor_is_taken_in_with_its_history(workspace: Path) -> None:
    path = mf.scope_dir(workspace, "project") / "rules.md"               # what the person told Axon itself: test_memory_review.py
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("- Run ruff before every commit.\n- The api port is 8080.\n- Old line about the wiki.\n")
    assert len(texts(workspace)) == 3
    old = fact(workspace, "The api port is 8080.")
    raw = path.read_text().replace("8080", "9090").replace("- Old line about the wiki.", "- Reviews need two people.")
    path.write_text(raw)
    assert texts(workspace) == ["Reviews need two people.", "Run ruff before every commit.", "The api port is 9090."]
    assert path.read_text() == raw
    new, gone = fact(workspace, "The api port is 9090."), store().fact(old["id"], store().visible(workspace))
    assert (gone["status"], gone["superseded_by"], new["origin"]) == ("superseded", new["id"], "file")
    assert gone["ended_at"] == new["said_at"]
    assert store().buried(workspace, "Old line about the wiki.")


def test_a_deleted_file_retires_its_facts_and_a_moved_folder_forgets_nothing(workspace: Path) -> None:
    said = Who("said", 0.7, "auto-capture")
    add(workspace, "One", "The staging host is alpha.example.", who=said)
    (mf.scope_dir(workspace, "project") / "one.md").unlink()
    assert texts(workspace) == [] and store().buried(workspace, "The staging host is alpha.example.")
    add(workspace, "Two", "The billing host is beta.example.", who=said)
    mf.scope_dir(workspace, "project").rename(workspace / "elsewhere")
    assert texts(workspace) == [] and not store().buried(workspace, "The billing host is beta.example.")


def test_a_secret_in_a_note_is_not_copied_into_the_database(workspace: Path) -> None:
    key = "sk-ant-api03-" + "Ab3dE5gH7jK9mN1pQ" * 3
    folder = mf.scope_dir(workspace, "project")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "keys.md").write_text(f"- the key is {key}\n- The api port is 8080.\n")
    assert texts(workspace) == ["The api port is 8080."]
    assert key.encode() not in b"".join(p.read_bytes() for p in store().home.glob("memory.db*"))


# ─── first use ──────────────────────────────────────────────────────────────

def old_notes(ws: Path) -> dict[str, bytes]:
    folder = mf.scope_dir(ws, "project")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "conventions.md").write_text("---\nname: Conventions and rules\ntype: feedback\n---\n\n# Conventions and rules\n\n- Never push to main.\n- Use pytest, not unittest.\n")
    (folder / "legacy.md").write_text("The build needs node 22.\nIt fails on 20.\n\nSecond paragraph, with ünicode.\n")
    (folder / "MEMORY.md").write_text("- [Conventions](conventions.md) - rules\n")
    return {p.name: p.read_bytes() for p in folder.glob("*.md")}


def test_first_use_backs_up_reads_everything_and_changes_nothing(workspace: Path) -> None:
    before = old_notes(workspace)
    got = texts(workspace)
    folder = mf.scope_dir(workspace, "project")
    assert {p.name: p.read_bytes() for p in folder.glob("*.md")} == before
    assert got == ["Never push to main.", "Second paragraph, with ünicode.", "The build needs node 22.\nIt fails on 20.", "Use pytest, not unittest."]
    [copy] = list(importer.backup_root().iterdir())
    assert {p.name: p.read_bytes() for p in copy.glob("*.md")} == before
    ms._OPEN.pop(str(ms.path())).db.close()                              # a restart: nothing is done twice
    assert texts(workspace) == got and len(list(importer.backup_root().iterdir())) == 1


def test_an_interrupted_first_use_starts_again(workspace: Path) -> None:
    old_notes(workspace)
    code = ("import os, sys\nfrom pathlib import Path\nfrom axon.memory import store as ms, importer\n"
            "n = 0\norig = ms.Store._ingest\ndef die(*a, **k):\n    global n\n    n += 1\n    if n == 2: os._exit(9)\n    return orig(*a, **k)\n"
            "ms.Store._ingest = die\nms.get().sync(Path(sys.argv[1]))")
    p = run(code, str(workspace))
    p.communicate(timeout=60)
    assert p.returncode == 9
    assert store().db.one("SELECT COUNT(*) FROM facts")[0] == 0          # type: ignore[index]
    assert len(texts(workspace)) == 4


def test_when_first_use_fails_the_notes_work_as_plain_files_and_say_why(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = old_notes(workspace)
    monkeypatch.setattr(importer, "missing", lambda *a: ["legacy.md: something"])
    assert texts(workspace) == []
    assert "could not be read in" in store().state(workspace)["problems"][0]
    add(workspace, "New", "The docs folder is generated.")
    assert (mf.scope_dir(workspace, "project") / "new.md").is_file()
    assert (mf.scope_dir(workspace, "project") / "legacy.md").read_bytes() == before["legacy.md"]


def test_an_older_database_is_upgraded_and_a_newer_one_refused(tmp_path: Path) -> None:
    p, now = tmp_path / "memory.db", mdb.SCHEMA
    d = mdb.Db(p)
    with d.tx() as c:
        c.execute("INSERT INTO scopes(kind, root, key, created) VALUES('browser', '', 'b', 1)")
    d.close()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(mdb, "SCHEMA", now + 1)
        with pytest.raises(mdb.StoreUnavailable, match="cannot upgrade"):
            mdb.Db(p)
        m.setitem(mdb.MIGRATIONS, now, ("ALTER TABLE scopes ADD COLUMN extra TEXT NOT NULL DEFAULT 'x'",))
        d = mdb.Db(p)
        assert tuple(d.one("SELECT kind, extra FROM scopes")) == ("browser", "x") and d.meta("schema") == str(now + 1)      # type: ignore[arg-type]
        d.close()
    with pytest.raises(mdb.StoreUnavailable, match="newer version"):
        mdb.Db(p)


def test_a_broken_database_does_not_take_the_notes_away(workspace: Path) -> None:
    ms.path().parent.mkdir(parents=True, exist_ok=True)
    ms.path().write_bytes(b"not a database at all, sorry" * 100)
    assert ms.get() is None and "memory database" in ms.why_off()
    add(workspace, "New", "The docs folder is generated.")
    assert [m.name for m in mf.list_memories(workspace, ("project",))] == ["New"]


# ─── what replaces what ─────────────────────────────────────────────────────

def test_a_person_contradicting_an_older_note_replaces_it_and_keeps_its_history(workspace: Path) -> None:
    add(workspace, "Ports", "- The api port is 8080.\n- The web port is 3000.")
    old = fact(workspace, "The api port is 8080.")
    res = add(workspace, "New port", "The api port is 9090.")
    assert res.replaced == ["The api port is 8080."] and "Replaced what it contradicts" in res.notes()[0]
    assert texts(workspace) == ["The api port is 9090.", "The web port is 3000."]
    now = fact(workspace, "The api port is 9090.")
    assert [f["id"] for f in store().replaced(now["id"], store().visible(workspace))] == [old["id"]]


def test_an_older_statement_never_replaces_a_newer_one(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 9090.", who=Who("said", 0.7, "auto-capture"))
    late = Who("said", 0.7, "auto-capture", said_at=time.time() - 86400)
    d = store().decide(workspace, "project", "The api port is 8080.", late)
    assert (d.action, len(d.old)) == ("propose", 1)
    assert store().decide(workspace, "project", "The api port is 8080.", Who("said", 0.7, "auto-capture")).action == "supersede"


def test_a_less_trusted_statement_never_replaces_a_better_one(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 9090.")                                                         # by hand: trust 1
    for who in (Who("said", 0.7, "auto-capture"), Who("model", 0.5, "model"), Who("repo", 0.4, "the repository")):
        assert store().decide(workspace, "project", "The api port is 8080.", who).action == "propose"
    assert texts(workspace) == ["The api port is 9090."]


def test_a_pinned_fact_is_only_replaced_after_a_question(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 9090.")
    assert store().pin(fact(workspace, "The api port is 9090.")["id"], store().visible(workspace))
    assert store().decide(workspace, "project", "The api port is 8080.", Who()).action == "propose"


# ─── one project cannot reach another's facts ───────────────────────────────

def test_a_number_from_another_project_finds_nothing(workspace: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    add(other, "Port", "The api port is 9090.")
    add(workspace, "Docs", "The docs folder is generated.")
    st, mine = store(), store().visible(workspace)
    fid = fact(other, "The api port is 9090.")["id"]
    pid = st.propose(other, "retire", old="The api port is 9090.", file="port.md")
    assert st.fact(fid, mine) is None and st.versions(fid, mine) == [] and st.chain([fid], mine) == set()
    assert st.pin(fid, mine) is False
    assert st.proposal(workspace, pid) is None
    st.settle(workspace, pid, "accepted")
    assert texts(other) == ["The api port is 9090."] and st.proposal(other, pid)["status"] == "open"


def test_a_proposal_about_a_fact_that_changed_since_is_stale(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 9090.")
    st = store()
    pid = st.propose(workspace, "retire", old="The api port is 9090.", file="port.md")
    assert st.current(st.proposal(workspace, pid))["text"] == "The api port is 9090."
    edit.change(workspace, "project", "port.md", replace={"The api port is 9090.": "The api port is 9090 on every host."})
    assert st.current(st.proposal(workspace, pid)) is None


# ─── deleted means deleted ──────────────────────────────────────────────────

AUTO = Who("said", 0.7, "auto-capture")


def forget(ws: Path, text: str) -> int:
    return hub.forget(ws, hub.forget_matches(ws, text))


def test_a_forgotten_statement_is_kept_out_reworded_or_not(workspace: Path) -> None:
    add(workspace, "Deploy", "Deploys go out through the blue pipeline on heron.")
    forget(workspace, "blue pipeline")
    st = store()
    for t in ("Deploys go out through the blue pipeline on heron.", "deploys go through the blue pipeline on heron"):
        assert st.decide(workspace, "project", t, AUTO).action == "blocked", t
    assert st.decide(workspace, "project", "Deploys go out through the green pipeline on falcon.", AUTO).action == "add"
    add(workspace, "Deploy", "Deploys go out through the blue pipeline on heron.")                          # the person says it again
    assert st.decide(workspace, "project", "Deploys go out through the blue pipeline on heron.", AUTO).action == "known"


def test_forgetting_a_replacement_does_not_bring_back_what_it_replaced(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 8080.")
    add(workspace, "New port", "The api port is 9090.")
    forget(workspace, "9090")
    assert texts(workspace) == []
    assert store().decide(workspace, "project", "The api port is 8080.", AUTO).action == "blocked"
    assert store().decide(workspace, "project", "The api port is 5555.", AUTO).action == "add"


def test_forget_clears_quotes_proposals_and_log_but_can_be_restored(workspace: Path) -> None:
    add(workspace, "Port", "The api port is 9090.", who=Who(quote="ok so the api port is 9090."))
    st = store()
    fid = fact(workspace, "The api port is 9090.")["id"]
    st.propose(workspace, "retire", old="The api port is 9090.", file="port.md")
    with st.db.tx() as c:
        c.execute("INSERT INTO retrieval_log(session, turn, fact_id, rank, score, why, tokens, ts) VALUES('s', 1, ?, 1, 1, 'port', 5, 1)", (fid,))
    forget(workspace, "9090")
    assert st.db.one("SELECT 1 FROM sources WHERE quote<>''") is None
    assert st.db.one("SELECT 1 FROM proposals") is None and st.db.one("SELECT 1 FROM retrieval_log") is None
    for t in ("facts_fts", "facts_tri"):
        assert st.db.one(f"SELECT 1 FROM {t}") is None
    assert mf.restore(workspace, "port.md")
    assert fact(workspace, "The api port is 9090.")["id"] == fid


# ─── this chat only ─────────────────────────────────────────────────────────

def test_a_note_for_one_chat_is_seen_by_that_chat_only(workspace: Path) -> None:
    st = store()
    fid = st.note_for("session", "Do not run the linter.", Who(), session="s1")
    assert [f["id"] for f in st.facts(st.visible(workspace, "s1"))] == [fid]
    assert not st.facts(st.visible(workspace, "s2"))
    assert st.end("s1") == 1 and not st.facts(st.visible(workspace, "s1"))
