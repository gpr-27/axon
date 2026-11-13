"""Regression tests from the session + skills audit: session ids that look like subagent ids, YAML inline
comments in skill frontmatter, and the main → master fallback of the skill importer."""
from __future__ import annotations

import io
import json
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon import storage
from axon.session.store import SessionStore
from axon.skills import importer
from axon.skills.manager import SkillManager, parse_frontmatter

_TURN = {"type": "assistant_turn", "timestamp": 1.0,
         "data": {"text": "x", "model": "claude-sonnet-4-5", "usage": {"input": 1000, "output": 500}}}


def _add_subagent_transcript(store: SessionStore, session_id: str) -> None:
    sub = store.path_for(f"{session_id}_sub_1")
    sub.parent.mkdir(parents=True, exist_ok=True)
    sub.write_text(json.dumps({**_TURN, "timestamp": time.time()}) + "\n", encoding="utf-8")


# ── session ids ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("folder", ["pub sub demo", "sub", "a_sub_sub_b", "my.sub.project"])
def test_new_session_id_never_looks_like_a_subagent_id(tmp_path: Path, folder: str):
    """A workspace called "pub sub demo" used to give session_…_pub_sub_demo_…: every place that splits an id on
    "_sub_" then took "session_…_pub" for the parent session, so subagent transcripts landed in a phantom folder."""
    ws = tmp_path / folder
    ws.mkdir()
    store = SessionStore(ws)
    sid = store.open()
    assert "_sub_" not in sid
    assert sid.rsplit("_sub_", 1)[0] == sid
    assert storage.split_subagent_id(sid) == (sid, None)
    assert store.active_file.name == "session.jsonl"
    store.append_user("hello")
    assert store.exists(sid) and [m.session_id for m in store.list_recent()] == [sid]


def test_subagent_cost_is_counted_when_the_workspace_name_holds_sub(tmp_path: Path):
    ws = tmp_path / "pub sub demo"
    ws.mkdir()
    store = SessionStore(ws)
    sid = store.open()
    store.append_user("hello")
    _add_subagent_transcript(store, sid)
    assert store.load_ledger(sid, "claude-sonnet-4-5").total_output_tokens == 500


def test_subagent_cost_is_counted_for_an_older_id_that_contains_sub(tmp_path: Path):
    """Sessions created before the id fix keep their id; their subagents' cost must still be added on resume."""
    store = SessionStore(tmp_path)
    sid = store.open("session_20260101_000000_pub_sub_demo_abc123")
    store.append_user("hello")
    _add_subagent_transcript(store, sid)
    assert store.load_ledger(sid, "claude-sonnet-4-5").total_output_tokens == 500
    # a subagent's own id still gets only its own turns
    assert store.load_ledger(f"{sid}_sub_1", "claude-sonnet-4-5").total_output_tokens == 500


def test_branch_named_like_a_subagent_is_still_a_session(tmp_path: Path, capsys):
    """/branch sub_3 built "<id>_branch_sub_3", which storage reads as subagent 3 of "<id>_branch"."""
    from axon.session.interactive import handle_branch
    store = SessionStore(tmp_path)
    old = store.open()
    store.append_user("hello")
    agent = SimpleNamespace(session=store, conversation=SimpleNamespace(messages=[{"role": "user", "content": "hello"}]))
    handle_branch(agent, "sub_3")
    new = store.active_session_id
    assert new != old
    assert storage.split_subagent_id(new) == (new, None)
    assert store.active_file.name == "session.jsonl"
    assert new in [m.session_id for m in store.list_recent()]


# ── skill frontmatter ───────────────────────────────────────────────────────

_COMMENTED = """---
name: deploy-prod
description: Deploy to production
disable-model-invocation: true   # only a human may start this
user-invocable: false # hidden from the menu
context: fork # isolated
model: sonnet # fast
allowed-tools: Read, Grep # read-only
paths:
  - src/** # sources
  - "docs/#index.md"
---
body
"""


def test_inline_yaml_comment_does_not_change_a_flag(tmp_path: Path):
    """`disable-model-invocation: true  # note` was read as the text "true  # note", i.e. not true: the model could
    start a skill its author reserved for the user."""
    folder = tmp_path / ".axon" / "skills" / "deploy-prod"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(_COMMENTED, encoding="utf-8")
    skill = SkillManager(tmp_path).skills["deploy-prod"]
    assert skill.disable_model_invocation is True
    assert skill.user_invocable is False
    assert skill.context == "fork"
    assert skill.model == "sonnet"
    assert skill.allowed_tools == ["Read", "Grep"]
    assert skill.paths == ["src/**", "docs/#index.md"]


def test_hash_that_is_not_a_comment_is_kept():
    fm, body = parse_frontmatter(
        '---\nname: x\ndescription: "Fix issue #12 fast"\nlanguage: C# and F#\nhomepage: https://example.com/a#top\n'
        "note: 'it''s #1'\nargument-hint: [issue-number]\n---\nBody # not frontmatter\n")
    assert fm["description"] == "Fix issue #12 fast"
    assert fm["language"] == "C# and F#"
    assert fm["homepage"] == "https://example.com/a#top"
    assert "#1" in fm["note"]
    assert fm["argument-hint"] == ["issue-number"]
    assert body == "Body # not frontmatter"


# ── skill importer ──────────────────────────────────────────────────────────

def _tarball(top: str = "repo-master") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"---\nname: x\ndescription: d\n---\nhello\n"
        info = tarfile.TarInfo(f"{top}/SKILL.md")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _only_master(url: str) -> bytes:
    if url.endswith("/main"):
        raise OSError("HTTP 404")
    return _tarball()


@pytest.mark.parametrize("source", ["acme/skills-repo", "tree-sitter/skills-repo", "acme/blobstore-skill",
                                    "https://github.com/tree-sitter/skills-repo"])
def test_master_fallback_for_a_repo_whose_name_holds_tree_or_blob(source: str):
    """The fallback was skipped whenever "tree" or "blob" appeared anywhere in the source text."""
    assert "SKILL.md" in importer.fetch_skill_bundle(source, fetch=_only_master).files


def test_a_url_that_names_its_branch_does_not_fall_back():
    with pytest.raises(ConnectionError):
        importer.fetch_skill_bundle("https://github.com/acme/skills-repo/tree/main", fetch=_only_master)
