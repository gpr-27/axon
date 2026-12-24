"""Encryption of saved data (SEC-15, RT-06)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path

import pytest

from axon import notices, storage
from axon.runtime.store import Store
from axon.session import crypto
from axon.session.store import SessionStore


@pytest.fixture(autouse=True)
def _passphrase(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "pw")
    notices.drain()


def _chat(tmp_path: Path, name: str, *texts: str) -> SessionStore:
    store = SessionStore(tmp_path, session_dir=tmp_path / "s")
    store.open(name)
    for t in texts:
        store.append_user(t)
    return store


def _texts(store: SessionStore, name: str) -> list[str]:
    return [m["content"] for m in store.read_conversation(name).messages]


def _said() -> str:
    return " ".join(notices.drain())


@pytest.mark.parametrize("change, said", [
    (lambda ls: ls[:2] + ls[3:], "removed"),                     # deleted
    (lambda ls: ls[:1] + [ls[2], ls[1], ls[3]], "out of order"),  # swapped
    (lambda ls: ls + [ls[-1]], "repeat"),
    (lambda ls: ls + ['{"type": "user_message", "data": {"content": "injected"}}'], "not encrypted"),
    (lambda ls: ['{"type": "user_message", "data": {"content": "injected"}}'] + ls, "not encrypted"),
])
def test_a_changed_transcript_is_reported(tmp_path, change, said):
    store = _chat(tmp_path, "a", "one", "two", "three")
    path = store.active_file
    path.write_text("\n".join(change(path.read_text().splitlines())) + "\n")
    assert "injected" not in _texts(store, "a")
    assert said in _said()


def test_a_record_of_another_chat_is_left_out(tmp_path):
    other = _chat(tmp_path, "b", "from b").active_file.read_text().splitlines()[-1]
    store = _chat(tmp_path, "a", "one")
    with open(store.active_file, "a") as f:
        f.write(other + "\n")
    assert _texts(store, "a") == ["one"]
    assert "another chat" in _said()


@pytest.mark.parametrize("wrong", ["other", ""])
def test_wrong_passphrase_raises_and_writes_nothing(tmp_path, monkeypatch, wrong):
    store = _chat(tmp_path, "a", "one")
    before = store.active_file.read_bytes()
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", wrong)
    with pytest.raises(crypto.PassphraseError):
        store.read_conversation("a")
    with pytest.raises(crypto.PassphraseError):
        store.append_user("two")
    assert store.active_file.read_bytes() == before


def test_old_format_and_plain_start_still_open(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "")
    store = _chat(tmp_path, "a", "plain")
    salt, nonce = os.urandom(16), os.urandom(16)
    keys = hashlib.pbkdf2_hmac("sha256", b"pw", salt, 100_000, 64)
    text = b'{"type": "user_message", "data": {"content": "old"}}'
    stream = b"".join(hmac.new(keys[:32], nonce + i.to_bytes(4, "big"), hashlib.sha256).digest() for i in range(4))
    ct = bytes(a ^ b for a, b in zip(text, stream))
    tag = hmac.new(keys[32:], salt + nonce + ct, hashlib.sha256).digest()
    with open(store.active_file, "a") as f:
        f.write("ENC:v1:" + base64.b64encode(salt + nonce + ct + tag).decode() + "\n")
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "pw")
    store.append_user("new")
    assert _texts(store, "a") == ["plain", "old", "new"]
    assert not _said()


def test_a_copied_chat_opens_under_its_new_name(tmp_path):
    store = _chat(tmp_path, "a", "one", "two")
    target = tmp_path / "s" / "c" / "session.jsonl"
    target.parent.mkdir()
    crypto.rebind(store.active_file, target)
    assert _texts(store, "c") == ["one", "two"]
    assert not _said()


def test_runtime_database_and_history_hold_no_plain_text(tmp_path, monkeypatch):
    db = Store(tmp_path / "run" / "axon.db")
    db.accept_input("s1", "unsent secret words", boot="b", event=(None, "user", {"text": "unsent secret words"}))
    storage.record_history(tmp_path, "typed secret words " + "x", "s1", {1: "pasted secret words"})
    assert db.waiting_inputs("s1")[0]["text"] == "unsent secret words"
    assert db.events("s1")[0][0]["data"]["text"] == "unsent secret words"
    crypto._keys.cache_clear()
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "other")
    assert db.waiting_inputs("s1") == [] and db.events("s1") == ([], True)
    assert storage.read_jsonl(storage.user_file("history.jsonl")) == []
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "pw")
    assert db.waiting_inputs("s1")                               # kept, not dropped
    db.close()
    for f in [*(tmp_path / "run").iterdir(), *(tmp_path / "home").rglob("*")]:
        if f.is_file():
            assert b"secret words" not in f.read_bytes(), f
