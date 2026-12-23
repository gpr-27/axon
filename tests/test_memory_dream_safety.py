"""A dream changes only what the model saw in full and named, and undoing one keeps everything done since."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from axon.features import memory_dream as md
from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.providers.base import AssistantTurn, TextBlock, Usage
from tests.fakes import FakeProvider


@pytest.fixture(autouse=True)
def _home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXON_HOME", str(isolate_user_home / ".axon"))


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


class Echo(FakeProvider):
    """Repeats every note it was given, word for word."""

    def __init__(self, extra: str = "", stop: str = "end_turn") -> None:
        super().__init__([])
        self.extra, self.stop = extra, stop
        self.seen: list[str] = []

    def stream(self, **kw):
        sent = kw["messages"][0]["content"]
        blocks = re.findall(r"<note\b.*?</note>", sent, re.S)
        self.seen = [m for b in blocks for m in re.findall(r'file="([^"]+)"', b)]
        self._turns = [AssistantTurn([TextBlock("\n".join(blocks) + self.extra)], self.stop, usage=Usage(input=10, output=10))]
        yield from super().stream(**kw)


def say(text: str, stop: str = "end_turn") -> FakeProvider:
    return FakeProvider([AssistantTurn([TextBlock(text)], stop, usage=Usage(input=10, output=10))])


def note(ws: Path, name: str, body: str, **kw) -> Path:
    return mf.write_memory(ws, "project", name=name, body=body, file=f"{name.lower()}.md", **kw).path


def live(ws: Path) -> dict[str, str]:
    return {m.file: m.path.read_text(encoding="utf-8") for m in md.current_notes(ws)}


# ─── a note the model did not see whole stays as it is ───────────────────────

@pytest.mark.parametrize("count,size", [(1, 40), (13, 3000), (3, 6000), (3, 50_000), (120, 300)])
def test_an_echo_model_changes_nothing_at_any_size(ws: Path, count: int, size: int) -> None:
    for i in range(count):
        note(ws, f"Note{i}", (f"- fact {i} about the project\n" * (size // 28 + 1))[:size].strip() + f"\n- last line {i}")
    note(ws, "Small", "- one short note")
    before = live(ws)
    p = md.dream(ws, Echo(), "m")
    assert {x["kind"] for x in md.diff(ws, p)} == {"unchanged"}
    res = md.apply(ws, p)
    assert res["written"] == 0 and res["removed"] == 0 and live(ws) == before


def test_notes_that_are_all_too_long_are_named_and_no_model_is_paid(ws: Path) -> None:
    note(ws, "Huge", "y" * 40_000)
    echo = Echo()
    with pytest.raises(RuntimeError, match="huge.md: too long"):
        md.dream(ws, echo, "m")
    assert echo.requests == []


def test_an_echo_of_awkward_notes_changes_nothing(ws: Path) -> None:
    note(ws, "Quotes", "Say \"hi\" with a > b", description='uses "double" quotes and a > sign ' + "long " * 60)
    note(ws, "Fence", "Run:\n\n```bash\nmake test\n```\n\nand read the output")
    note(ws, "Tags", "The format is <note file=\"x.md\">text</note> and more text after it")
    d = mf.scope_dir(ws, "project")
    (d / "my own notes.md").write_text("# Mine\n\nwritten by hand", encoding="utf-8")
    before = live(ws)
    p = md.dream(ws, Echo(), "m")
    md.apply(ws, p)
    assert live(ws) == before


def test_what_did_not_fit_is_said_and_comes_first_next_time(ws: Path) -> None:
    for i in range(12):
        note(ws, f"Note{i}", f"- fact {i}\n" + "x" * 2500)
    note(ws, "Huge", "y" * 40_000)
    first = Echo()
    p = md.dream(ws, first, "m")
    left = {x["file"] for x in p.untouched}
    assert "huge.md" in left and left and set(first.seen).isdisjoint(left) and len(first.seen) + len(left) == 13
    assert f"{len(left)} not looked at" in md.summary_line(md.diff(ws, p))
    second = Echo()
    md.dream(ws, second, "m")
    assert left - {"huge.md"} <= set(second.seen)


def test_only_a_named_removal_of_a_shown_note_removes(ws: Path) -> None:
    note(ws, "Keep", "- keep me")
    note(ws, "Dup", "- duplicate")
    note(ws, "Huge", "z" * 40_000)
    p = md.dream(ws, say('<note file="new.md" type="project" name="New" description="d">fact</note>\n'
                         '<dropped file="dup.md">duplicate</dropped><dropped file="huge.md">old</dropped><dropped file="ghost.md">?</dropped>'), "m")
    kinds = {x["file"]: x["kind"] for x in md.diff(ws, p)}
    assert kinds == {"new.md": "added", "dup.md": "removed", "keep.md": "unchanged", "huge.md": "unchanged"}
    md.apply(ws, p)
    assert set(live(ws)) == {"keep.md", "huge.md", "new.md"}


def test_a_removal_alone_is_a_usable_answer(ws: Path) -> None:
    note(ws, "Keep", "- keep me")
    note(ws, "Dup", "- duplicate")
    md.apply(ws, md.dream(ws, say('<dropped file="dup.md">duplicate</dropped>'), "m"))
    assert set(live(ws)) == {"keep.md"}


@pytest.mark.parametrize("name", ["huge.md", "HUGE.md"])
def test_an_answer_cannot_overwrite_a_note_it_did_not_see(ws: Path, name: str) -> None:
    path = note(ws, "Huge", "z" * 40_000)
    note(ws, "Small", "- small")
    before = path.read_text()
    p = md.dream(ws, say(f'<note file="{name}" type="project" name="Huge" description="d">short version</note>'), "m")
    md.apply(ws, p)
    assert path.read_text() == before and len(live(ws)) == 3       # the new text went to a file of its own


def test_a_cut_off_answer_is_refused(ws: Path) -> None:
    note(ws, "Keep", "- keep me")
    for provider in (Echo(stop="max_tokens"), say('<note file="keep.md" type="project" name="Keep" description="d">- ke')):
        with pytest.raises(RuntimeError, match="cut off"):
            md.dream(ws, provider, "m")
    assert md.list_proposals(ws) == []


def test_a_note_holding_a_secret_is_not_sent_or_changed(ws: Path) -> None:
    path = mf.scope_dir(ws, "project") / "access.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nname: Access\ndescription: how to log in\ntype: project\n---\n\nthe staging db password is hunter2-x\n", encoding="utf-8")
    note(ws, "Other", "- other")
    echo = Echo()
    p = md.dream(ws, echo, "m")
    assert "hunter2" not in json.dumps(echo.requests[0]["messages"]) and [x["file"] for x in p.untouched] == ["access.md"]
    md.apply(ws, p)
    assert "hunter2-x" in path.read_text()


def test_an_edit_made_while_the_model_was_working_blocks_the_apply(ws: Path) -> None:
    path = note(ws, "Keep", "- keep me")

    class EditsMeanwhile(Echo):
        def finalize(self):
            mf.write_memory(ws, "project", name="Keep", body="- corrected by the user", file="keep.md")
            return super().finalize()

    p = md.dream(ws, EditsMeanwhile(), "m")
    with pytest.raises(ValueError, match="changed since the dream read"):
        md.apply(ws, p)
    assert "corrected by the user" in path.read_text()


def test_a_proposal_from_before_these_rules_is_not_applied(ws: Path) -> None:
    note(ws, "Keep", "- keep me")
    p = md.dream(ws, Echo(), "m")
    f = md.dreams_dir(ws) / p.id / "proposal.json"
    d = json.loads(f.read_text())
    del d["shown"]
    f.write_text(json.dumps(d))
    with pytest.raises(ValueError, match="run /dream again"):
        md.apply(ws, md.load(ws, p.id))


# ─── undo ────────────────────────────────────────────────────────────────────

CHANGES = ('<note file="a.md" type="project" name="A" description="d">- a, rewritten</note>'
           '<note file="b.md" type="project" name="B" description="d">- b, rewritten</note>'
           '<note file="new.md" type="project" name="New" description="d">- new</note><dropped file="c.md">stale</dropped>')


@pytest.fixture()
def applied(ws: Path) -> tuple[Path, md.Proposal, dict[str, str]]:
    for n in "ABC":
        note(ws, n, f"- {n.lower()}, original")
    before = live(ws)
    p = md.dream(ws, say(CHANGES), "m")
    md.apply(ws, p)
    assert set(live(ws)) == {"a.md", "b.md", "new.md"}
    return ws, md.load(ws, p.id), before


def test_undo_puts_back_exactly_what_was_there(applied) -> None:
    ws, p, before = applied
    assert md.undo(ws, p)["restored"] == 4
    assert live(ws) == before and md.load(ws, p.id).status == "undone"


def test_undo_keeps_a_note_added_later(applied) -> None:
    ws, p, before = applied
    note(ws, "Later", "- added after the dream")
    md.undo(ws, p)
    now = live(ws)
    assert "added after the dream" in now.pop("later.md") and now == before


def test_undo_leaves_a_corrected_note_and_says_so(applied) -> None:
    ws, p, before = applied
    note(ws, "A", "- a, corrected by the user")
    note(ws, "New", "- new, extended by the user")
    with pytest.raises(ValueError, match="a.md, new.md") as e:
        md.undo(ws, p)
    assert "Put back 2 notes" in str(e.value)
    now = live(ws)
    assert "corrected by the user" in now["a.md"] and "extended by the user" in now["new.md"]
    assert now["b.md"] == before["b.md"] and now["c.md"] == before["c.md"]
    with pytest.raises(ValueError, match="Nothing was put back"):
        md.undo(ws, md.load(ws, p.id))
    assert live(ws) == now


def test_undo_does_not_bring_back_a_note_deleted_or_recreated_later(applied) -> None:
    ws, p, _before = applied
    mf.delete_memory(ws, mf.find_memory(ws, "project:b"))
    note(ws, "C", "- c, written again by the user")
    with pytest.raises(ValueError, match="b.md, c.md"):
        md.undo(ws, p)
    now = live(ws)
    assert "b.md" not in now and "written again" in now["c.md"]


def test_an_apply_that_stops_half_way_can_be_undone(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in "ABC":
        note(ws, n, f"- {n.lower()}, original")
    before = live(ws)
    p = md.dream(ws, say(CHANGES), "m")

    def full(*_a, **_k):
        raise OSError("disk full")

    with monkeypatch.context() as mp:
        mp.setattr(mf, "delete_memory", full)
        with pytest.raises(OSError):
            md.apply(ws, p)
    md.undo(ws, md.load(ws, p.id))
    assert live(ws) == before


def test_a_dream_applied_by_an_older_version_can_still_be_undone(applied) -> None:
    ws, p, before = applied
    f = md.dreams_dir(ws) / p.id / "proposal.json"
    d = json.loads(f.read_text())
    del d["applied"], d["shown"]
    f.write_text(json.dumps(d))
    note(ws, "Later", "- added after the dream")
    md.undo(ws, md.load(ws, p.id))
    now = live(ws)
    assert now.pop("later.md") and now == before
    assert mh.versions(ws, mh.note_key("project", "a.md"))[-1].action == "restored"
