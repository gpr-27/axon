"""attachments/index.json: every way in ends there, under a readable name, with the message it was sent with."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from axon import storage
from axon.agent import attachments, images, large_input
from axon.session import guide

from test_guide import chat, say  # noqa: F401
from test_guide import home  # noqa: F401  (fixture)

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (64).to_bytes(4, "big") + (32).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"


@pytest.fixture(autouse=True)
def fresh():
    attachments.reset_for_tests()
    images._INGESTED_IMAGES.clear()


def index(agent, sid) -> list:
    return json.loads((agent.session.session_dir / sid / "attachments" / "index.json").read_text(encoding="utf-8"))


def send(agent, text: str) -> None:
    say(agent, text)
    guide.sent(agent, text)


def test_a_picture_is_kept_under_a_readable_name_and_marked_when_it_goes_out(home, tmp_path):
    agent, sid = chat(tmp_path)
    shot = tmp_path / "Screenshot 2026-12-30 at 9.26.49 PM.png"
    shot.write_bytes(PNG)
    att = images.ingest_image_file(str(shot))      # pasted, before there is any message
    assert att.cached_path == agent.session.session_dir / sid / "images" / "001-screenshot-2026-12-30-at-9-26-49-pm.png"
    assert att.cached_path.stat().st_mode & 0o777 == 0o600 or os.name == "nt"
    row = index(agent, sid)[0]
    assert row["sent_with"] is None and row["pixels"] == "64 × 32" and row["came_from"] == str(shot.resolve())
    send(agent, "why does the build fail?")
    send(agent, f"look at {att.label}")
    row = index(agent, sid)[0]
    assert (row["number"], row["kind"], row["sent_with"], row["message"]) == (1, "image", 2, f"look at {att.label}")
    images.ingest_image_file(str(att.cached_path))          # Axon's own copy named again
    assert len(index(agent, sid)) == 1
    images._INGESTED_IMAGES.clear()
    again = images.ingest_image_file(str(shot))             # the same picture given again: a new entry, one copy
    assert [r["number"] for r in index(agent, sid)] == [1, 2] and again.cached_path == att.cached_path


def test_an_upload_taken_out_before_sending_stays_unsent(home, tmp_path):
    agent, sid = chat(tmp_path)
    f = tmp_path / "notes.csv"
    f.write_text("a,b")
    attachments.ingest_file(f)
    send(agent, "never mind the file")
    assert index(agent, sid)[0]["sent_with"] is None


def test_the_clipboard_picture_is_stored_once(home, tmp_path):
    agent, sid = chat(tmp_path)
    temp = storage.active_session_subdir("images") / "clip_123456.png"
    temp.write_bytes(PNG)
    att = images.ingest_image_file(str(temp))
    assert att.cached_path.name == "001-pasted-image.png" and not temp.exists()
    assert index(agent, sid)[0]["came_from"] == "clipboard"


def test_large_pastes_are_named_by_their_first_words(home, tmp_path):
    agent, sid = chat(tmp_path)
    pastes = storage.active_session_subdir("pastes")
    text = "Traceback (most recent call last): boom\n" * 300
    own = pastes / "0123456789abcdef.txt"                    # what the terminal wrote as the paste arrived
    own.write_text(text)
    old = pastes / "fedcba9876543210.txt"                    # an older chat's transcript names this one
    old.write_text("old")
    os.utime(old, (1, 1))
    send(agent, "explain this:\n" + text)
    row = index(agent, sid)[0]
    assert row["file"] == "pastes/001-traceback-most-recent-call-last-boom.txt" and row["sent_with"] == 1
    assert not own.exists() and old.exists()
    path = large_input.save_full_text("a much larger thing " * 100, upload=True)
    assert path.name == "002-a-much-larger-thing-a-much.txt"
    assert large_input.save_full_text("not from the person").name[:3] != "003"


def test_a_paste_too_large_to_send_stays_where_the_message_says_it_is(home, tmp_path):
    from axon.ui import input as inp
    agent, sid = chat(tmp_path)
    log = "\n".join(f"line {i} of the log" for i in range(20_000))
    inp._save_paste(log)
    text = inp.expand_for_send("explain [Pasted text #1 +20000 lines]", {1: log}, 20_000)
    named = Path(re.search(r"saved at (\S+?\.txt)\.", text).group(1))
    older = [{"role": "user", "content": log + " from an earlier chat"}]
    large_input.shrink_messages(older, 20_000)                # done while the turn is prepared, before the message is marked
    named_before = Path(re.search(r"saved at (\S+?\.txt)\.", older[0]["content"]).group(1))
    send(agent, text)
    assert named.read_text() == log and named_before.read_text().startswith(log)
    assert [(r["file"], r["sent_with"]) for r in index(agent, sid)] == [(f"pastes/{named.name}", 1)]


def test_mentions_are_listed_without_a_copy(home, tmp_path):
    from axon.cli import expand_file_mentions
    agent, sid = chat(tmp_path)
    ws = agent.settings.workspace
    (ws / "app.py").write_text("print(1)\n")
    line = expand_file_mentions("read @app.py", ws)
    say(agent, "read @app.py")
    guide.sent(agent, line)
    row = index(agent, sid)[0]
    assert (row["kind"], row["file"], row["sent_with"]) == ("mention", "", 1) and row["came_from"] == str(ws / "app.py")


def test_web_and_browser_uploads_say_where_they_came_from(home, tmp_path):
    from axon.features.dash_runtime import Attachments
    agent, sid = chat(tmp_path)
    with attachments.coming_from("phone"):
        photo = Attachments().add_file("photo.png", PNG, agent.settings.workspace)
    shot = storage.state_path("browser_chats") / "c1" / "1700000000000.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(PNG + b"2")
    panel = images.ingest_image_file(str(shot))
    doc = shot.parent / "files" / "1_report.txt"
    doc.parent.mkdir()
    doc.write_text("quarterly")
    attachments.offer("[Attached file report.txt", doc, "report.txt", "browser")
    send(agent, f"see {photo['chip']} and {panel.label}\n\n[Attached file report.txt]\nquarterly\n[End of report.txt]")
    rows = index(agent, sid)
    assert [(r["kind"], r["came_from"], r["sent_with"]) for r in rows] == [("image", "phone", 1), ("page", "browser", 1),
                                                                        ("file", "browser", 1)]
    assert rows[2]["file"] == "attachments/003-report.txt"


def test_an_encrypted_chat_keeps_no_words_in_the_index(home, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse battery staple")
    agent, sid = chat(tmp_path, "my secret plan")
    path = large_input.save_full_text("Secretword " * 500, upload=True)
    send(agent, "Secretword " * 500)
    assert path.name == "001-pasted-text.txt"
    assert "Secretword" not in (agent.session.session_dir / sid / "attachments" / "index.json").read_text()


def test_memory_purge_finds_erased_words_in_the_index(home, tmp_path):
    from axon.memory import purge
    agent, sid = chat(tmp_path)
    say(agent, "Zebrafinch Quartz")
    large_input.save_full_text("Zebrafinch Quartz " * 50, upload=True)
    assert "index.json" in {p.name for p in purge._others(home, [])}
