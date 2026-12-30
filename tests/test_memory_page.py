"""~/.axon/MEMORIES.md and memories.json: everything Axon remembers, for the person."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.features import memory_page as page
from axon.session import layout


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AXON_HOME", str(tmp_path / ".axon"))
    monkeypatch.delenv("AXON_AUTO_MEMORY_DIR", raising=False)
    return tmp_path / ".axon"


def project(tmp_path: Path, name: str) -> Path:
    ws = tmp_path / name
    ws.mkdir()
    layout.touch_project(ws)
    return ws


def data(home: Path) -> dict:
    return json.loads((home / page.DATA).read_text())


def test_every_memory_is_there_with_its_day_author_chat_and_file(home, tmp_path):
    ws = project(tmp_path, "shop")
    key = layout.storage.project_key(ws)
    chat = home / "projects" / key / "sessions" / "session_1"
    chat.mkdir(parents=True)
    (chat / "README.md").write_text("x")
    (chat / "chat.json").write_text('{"title": "Fix the login"}')
    with mh.writing_as("user (/memory)", "session_1"):
        mf.write_memory(ws, "global", name="Short answers", body="I like short answers.", type_="user")
    with mh.writing_as("auto-capture", "session_1"):
        mf.write_memory(ws, "project", name="Conventions", body="- Use tabs", type_="feedback", file="conventions.md")
    with mh.writing_as("auto-capture", "session_gone"):
        mf.write_memory(ws, "project", name="Conventions", body="- Use tabs\n- Never push", type_="feedback", file="conventions.md")
    mf.write_memory(ws, "repo", name="Staging", body="staging.shop.test\n\nAsk Ann for access.", type_="reference")
    d = data(home)
    assert d["count"] == 4 and [m["text"] for m in d["every_project"]] == ["I like short answers."]
    mine = {m["text"]: m for m in d["projects"][0]["memories"]}
    assert mine["Use tabs"]["chat"] == {"id": "session_1", "title": "Fix the login", "page": f"projects/{key}/sessions/session_1/README.md"}
    assert mine["Never push"]["chat"] == {"id": "session_gone"} and mine["Never push"]["by"] == "Axon, from what you typed"
    assert "title" not in mine["Use tabs"]
    note = mine["staging.shop.test\n\nAsk Ann for access."]
    assert note["in_repository"] and note["title"] == "Staging" and Path(note["file"]).is_file() and note["by"] == "you"
    text = (home / page.PAGE).read_text()
    assert [ln for ln in text.splitlines() if ln.startswith("#")] == [
        "# What Axon remembers", "## In every project", "### About you", "## shop", "### How you want things done", "### Commands and references"]
    assert "Axon, from what you typed, in the chat [Fix the login][1]" in text and f"[1]: projects/{key}/sessions/session_1/README.md" in text
    assert "4 memories" in text and "- **Staging**\n\n  staging.shop.test\n" in text


def test_notes_of_another_repository_stay_without_being_read(home, tmp_path):
    one, two = project(tmp_path, "one"), project(tmp_path, "two")
    mf.write_memory(one, "repo", name="A", body="from one")
    (one / ".axon" / "memory" / "a.md").unlink()                 # Axon is not working there now, so it does not look
    mf.write_memory(two, "project", name="B", body="from two")
    assert {p["name"]: [m["text"] for m in p["memories"]] for p in data(home)["projects"]} == {"one": ["from one"], "two": ["from two"]}
    page.refresh(one)
    assert [p["name"] for p in data(home)["projects"]] == ["two"]


def test_the_page_says_so_when_the_last_memory_is_gone(home, tmp_path):
    ws = project(tmp_path, "shop")
    page.refresh(ws)
    assert not (home / page.PAGE).exists()                       # nothing remembered, nothing to show
    mf.write_memory(ws, "project", name="A", body="a secret plan")
    mf.delete_memory(ws, mf.list_memories(ws)[0])
    assert data(home)["count"] == 0 and "Nothing yet." in (home / page.PAGE).read_text()
    assert "secret plan" not in (home / page.PAGE).read_text() + (home / page.DATA).read_text()


def test_many_changes_are_one_update(home, tmp_path, monkeypatch):
    ws = project(tmp_path, "shop")
    seen = []
    monkeypatch.setattr(page, "refresh", lambda w=None: seen.append(w))
    items = [mf.ImportItem(name=f"n{i}", description="", type="project", body=f"text {i}", file=f"n{i}.md", status="new") for i in range(5)]
    assert len(mf.apply_import(ws, "project", items)) == 5 and seen == [ws]


def test_a_note_cannot_load_a_picture_or_hide_a_link(home, tmp_path):
    ws = project(tmp_path, "shop")
    mf.write_memory(ws, "repo", name="N", body="see ![x](http://evil.example/p.png) <img src=http://evil.example/q.png>\n\n```\na[0](b)\n```")
    text = (home / page.PAGE).read_text()
    assert "](http" not in text and "<img" not in text and "a[0](b)" in text


def test_a_deleted_project_takes_its_memories_along(home, tmp_path):
    from axon.commands.workspace_cmds import purge
    ws = project(tmp_path, "shop")
    mf.write_memory(ws, "project", name="A", body="only here")
    assert purge("project", ws, assume_yes=True)
    assert "only here" not in (home / page.PAGE).read_text() + (home / page.DATA).read_text()


def test_erased_words_leave_the_page(home, tmp_path):
    from axon.memory import purge, store
    ws = project(tmp_path, "shop")
    mf.write_memory(ws, "project", name="Conventions", body="- Use tabs\n- the plan is called walrus", file="conventions.md")
    st = store.get()
    fact = next(f for f in st.facts(st.visible(ws)) if "walrus" in f["text"])
    purge.erase(st, ws, [fact["id"]])
    assert [m["text"] for m in data(home)["projects"][0]["memories"]] == ["Use tabs"] and "walrus" not in (home / page.PAGE).read_text()


def test_a_note_the_model_writes_knows_its_chat(home, tmp_path):
    ws = project(tmp_path, "shop")
    path = mf.scope_dir(ws, "project") / "db.md"
    text, _ = mf.guard_write(ws, path, "The tests need Postgres.", "session_7")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    page.refresh(ws)
    row = data(home)["projects"][0]["memories"][0]
    assert row["chat"] == {"id": "session_7"} and row["by"] == "the model"


@pytest.mark.parametrize("words,kind", [("the staging server is staging.shop.test", "project"), ("always run ruff", "feedback"),
                                        ("run the tests with make test", "reference"), ("I like short answers", "user")])
def test_a_typed_note_gets_its_kind_and_whole_name(home, tmp_path, words, kind):
    from axon.agent.memory import MemoryStore
    ws = project(tmp_path, "shop")
    item = MemoryStore(ws).add(words)
    assert item.title == words and mf.list_memories(ws, ["repo"])[0].type == kind


def test_two_rules_in_one_line_are_two_memories():
    from axon.memory.extract import by_rules
    assert [f.text for f in by_rules("we use pytest, not unittest. never push to main without asking me")] == [
        "We use pytest, not unittest", "Never push to main without asking me"]
    assert [f.text for f in by_rules("use tabs, e.g. in every makefile")] == ["Use tabs, e.g. in every makefile"]


def test_a_memory_is_nothing_to_run_tests_for():
    from axon.features.suggest import edited_files
    step = lambda p: SimpleNamespace(kind="tool", data={"name": "Write", "input": {"file_path": p}})  # noqa: E731
    assert edited_files(SimpleNamespace(steps=[step("/h/.axon/projects/k/memory/a.md"), step("/w/app.py")])) == ["/w/app.py"]
