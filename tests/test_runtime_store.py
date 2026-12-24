"""The database behind the runtime: one winner per request, one run per send, no illegal step, and a file that opens safely."""
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time

import pytest

from axon.runtime import states as S
from axon.runtime import store as store_mod
from axon.runtime.api import RuntimeCore, open_core
from axon.runtime.store import (
    AlreadyAnswered, ArgumentsChanged, IllegalTransition, KeyReused, NewerSchema, Store, StoreError,
)


@pytest.fixture
def st():
    s = Store()
    yield s
    s.close()


def _run(st, sid="s1", state=S.RUNNING):
    rid = st.add_run(sid, boot="b", client="t")
    if state != S.STARTING:
        st.move_run(rid, S.RUNNING, event=(None, "turn_start", {}))
    return rid


def _ask(st, aid, run=None, args=None, expires=60.0):
    st.add_request(aid, "s1", boot="b", run_id=run, kind="approval", tool="Bash", args_hash=S.args_hash("Bash", args or {"command": "ls"}),
                   payload={"tool": "Bash"}, expires=time.time() + expires, event=(None, "approval_request", {"id": aid}))


def test_two_clients_answer_one_request_a_thousand_times_with_one_winner(st):
    for i in range(1000):
        aid = f"a{i}"
        _ask(st, aid)
        go, won, lost = threading.Barrier(2), [], []

        def answer(choice, by):
            go.wait(5)
            try:
                st.settle_request(aid, S.SELECTED, choice=choice, by=by, event=(None, "approval_resolved", {"id": aid, "by": by}))
                won.append((choice, by))
            except AlreadyAnswered as e:
                lost.append((e.row["choice"], e.row["answered_by"]))
        ts = [threading.Thread(target=answer, args=a) for a in (("once", "this computer"), ("deny", "a phone"))]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        assert len(won) == 1 and lost == won                # the loser is told who won, and with what
        row = st.request(aid)
        assert (row["choice"], row["answered_by"], row["state"]) == (*won[0], S.SELECTED)
    said = st.rows("SELECT count(*) AS n FROM events WHERE type = 'approval_resolved'")
    assert said[0]["n"] == 1000


def test_the_same_key_sent_from_many_threads_makes_one_run(st):
    go, got = threading.Barrier(8), []

    def send():
        go.wait(5)
        got.append(st.accept_input("s1", "hi", boot="b", key="key-00000001", text_hash="h", run=True, event=(None, "input_state", {})))
    ts = [threading.Thread(target=send) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert sum(new for _, new in got) == 1 and len({row["id"] for row, _ in got}) == 1
    assert len(st.live_runs("s1")) == 1 and len(st.events("s1")[0]) == 1
    with pytest.raises(KeyReused):
        st.accept_input("s1", "other", boot="b", key="key-00000001", text_hash="other", run=True)
    assert st.accept_input("s2", "hi", boot="b", key="key-00000001", text_hash="h")[1]      # a key belongs to its session
    assert st.accept_input("s1", "hi", boot="b")[1] and st.accept_input("s1", "hi", boot="b")[1]      # without a key: as before


@pytest.mark.parametrize("have", [*S.LIVE, *S.ENDED])
def test_only_the_listed_steps_are_possible(st, have):
    for to in (*S.LIVE, *S.ENDED):
        rid = _run(st, state=S.STARTING)
        with st.tx() as db:
            db.execute("UPDATE runs SET state = ? WHERE id = ?", (have, rid))
        before = st.rows("SELECT count(*) AS n FROM events")[0]["n"]
        if to in S.MOVES.get(have, ()):
            st.move_run(rid, to, event=(None, "run_state", {"state": to}))
            assert st.run(rid)["state"] == to
        else:
            with pytest.raises(IllegalTransition):
                st.move_run(rid, to, event=(None, "run_state", {"state": to}))
            assert st.run(rid)["state"] == have and st.rows("SELECT count(*) AS n FROM events")[0]["n"] == before


def test_a_change_and_its_event_are_stored_together_or_not_at_all(st, monkeypatch):
    rid = _run(st)
    monkeypatch.setattr(st, "_event", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    with pytest.raises(StoreError):
        st.move_run(rid, S.COMPLETED, event=(None, "turn_end", {}))
    with pytest.raises(StoreError):
        _ask(st, "a1", rid)
    assert st.run(rid)["state"] == S.RUNNING and st.request("a1") is None


def test_a_request_moves_its_run_to_waiting_and_back(st):
    rid = _run(st)
    _ask(st, "a1", rid)
    _ask(st, "a2", rid)
    assert st.run(rid)["state"] == S.WAITING
    st.settle_request("a1", S.SELECTED, choice="once", by="x")
    assert st.run(rid)["state"] == S.WAITING
    st.settle_request("a2", S.CANCELLED, choice="deny", by="stop")
    assert st.run(rid)["state"] == S.RUNNING


def test_an_answer_for_other_arguments_or_too_late_is_refused(st):
    _ask(st, "a1", args={"command": "ls"})
    with pytest.raises(ArgumentsChanged):
        st.settle_request("a1", S.SELECTED, choice="once", by="x", args_hash=S.args_hash("Bash", {"command": "rm -rf /"}))
    assert st.request("a1")["state"] == S.PENDING
    st.settle_request("a1", S.SELECTED, choice="once", by="x", args_hash=S.args_hash("Bash", {"command": "ls"}))
    _ask(st, "a2", expires=-1)
    with pytest.raises(AlreadyAnswered) as e:
        st.settle_request("a2", S.SELECTED, choice="once", by="x")
    assert e.value.row["answered_by"] == "timeout"
    with pytest.raises(KeyError):
        st.settle_request("nope", S.SELECTED, choice="once", by="x")


def test_the_file_and_its_folder_are_private(tmp_path):
    s = Store(tmp_path / "run" / "axon.db")
    s.add_event("s1", (None, "note", {}))
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / "run").stat().st_mode) == 0o700
        for f in (tmp_path / "run").iterdir():
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f.name
    assert s.row("PRAGMA journal_mode")["journal_mode"] == "wal"
    s.close()


def test_an_older_file_is_brought_forward_and_a_newer_one_is_refused(tmp_path):
    path = tmp_path / "axon.db"
    old = Store(path)
    old.add_event("s1", (None, "note", {"message": "kept"}))
    old.close()
    more = (*store_mod.MIGRATIONS, "ALTER TABLE runs ADD COLUMN extra TEXT; CREATE TABLE more (id TEXT)")
    new = Store(path, migrations=more)
    assert new.row("SELECT value FROM meta WHERE key = 'schema'")["value"] == "2"
    assert new.events("s1")[0][0]["data"] == {"message": "kept"} and new.rows("SELECT extra FROM runs") == [] == new.rows("SELECT * FROM more")
    new.close()
    with pytest.raises(NewerSchema, match="Update Axon"):
        Store(path)
    Store(path, migrations=more).close()                    # refusing it changed nothing


def test_a_migration_that_fails_leaves_the_old_file(tmp_path):
    path = tmp_path / "axon.db"
    Store(path).close()
    with pytest.raises(StoreError):
        Store(path, migrations=(*store_mod.MIGRATIONS, "CREATE TABLE more (id TEXT); NOT SQL"))
    s = Store(path)
    assert s.row("SELECT value FROM meta WHERE key = 'schema'")["value"] == "1"
    assert s.rows("SELECT name FROM sqlite_master WHERE name = 'more'") == []
    s.close()


def test_a_damaged_file_says_what_to_do(tmp_path):
    (tmp_path / "axon.db").write_bytes(b"this is not a database at all, not even close" * 40)
    with pytest.raises(StoreError, match="move it away"):
        Store(tmp_path / "axon.db")


def test_two_processes_open_a_new_file_at_once(tmp_path):
    code = """
import sys, time
from axon.runtime.api import open_core
while time.time() < float(sys.argv[2]): pass
core = open_core(sys.argv[1])
for i in range(50):
    core.store.add_event("s-" + sys.argv[3], (None, "note", {"i": i}))
row, new = core.store.accept_input("shared", "hi", boot=core.boot_id, key="one-key-1234", text_hash="h", run=True)
print("new" if new else "old")
core.close()
"""
    for n in range(3):
        path = tmp_path / f"r{n}" / "axon.db"
        at = str(time.time() + 1.5)
        ps = [subprocess.Popen([sys.executable, "-c", code, str(path), at, str(i)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
              for i in range(3)]
        outs = [p.communicate(timeout=40) for p in ps]
        assert [p.returncode for p in ps] == [0, 0, 0], outs
        assert sorted(o[0].strip() for o in outs) == ["new", "old", "old"]
        s = Store(path)
        assert [len(s.events(f"s-{i}")[0]) for i in range(3)] == [50, 50, 50] and len(s.live_runs("shared")) == 1
        s.close()


def test_old_events_go_and_a_reader_that_missed_some_is_told(st, monkeypatch):
    monkeypatch.setattr(store_mod, "_TRIM_EVERY_BYTES", 2000)
    monkeypatch.setattr(store_mod, "SESSION_EVENT_BYTES", 10_000)
    for i in range(300):
        st.add_event("s1", (None, "note", {"m": "x" * 200, "i": i}))
    kept = st.row("SELECT sum(length(json)) AS n, min(seq) AS low, max(seq) AS top FROM events")
    assert kept["n"] < 13_000 and kept["top"] == 300 and kept["low"] > 200
    assert st.events("s1", after=5) == ([], True)
    got, gap = st.events("s1", after=kept["low"] - 1)
    assert not gap and [e["seq"] for e in got] == list(range(kept["low"], 301))
    assert st.events("s1", after=999) == ([], True)          # a number that was never given out


def test_what_is_stored_has_no_secrets(st):
    secret = "sk-ant-api03-" + "A1b2C3d4" * 8
    st.add_event("s1", (None, "note", {"message": f"key {secret}"}))
    st.add_request("a1", "s1", boot="b", run_id=None, kind="approval", tool="Bash", args_hash="h", payload={"input": f"curl -H 'x-api-key: {secret}'"},
                   expires=time.time() + 9, event=(None, "approval_request", {"input": secret}))
    assert secret not in json.dumps(st.rows("SELECT * FROM events") + st.rows("SELECT * FROM approvals"))


class Host:
    """An agent that never runs: what it was told."""
    session_id, run_id = "s1", None

    def __init__(self):
        self.calls = []

    def send(self, line, **kw):
        self.calls.append(("send", line, kw))
        return {"queued": False}

    def settle(self, *a):
        self.calls.append(("settle", *a))

    def cancel(self):
        self.calls.append(("cancel",))
        return True


def test_the_small_api(tmp_path):
    core = open_core(tmp_path / "axon.db", owner="test")
    first = core.submit_input("s1", "hello", client_id="client-0001", client="cli")
    again = core.submit_input("s1", "hello", client_id="client-0001", client="cli")
    assert first["waiting"] and again == {**first, "repeated": True}          # no agent here: it waits, once
    with core.store.tx() as db:
        db.execute("UPDATE inputs SET created = created - 5")
    assert [w["text"] for w in core.waiting("s1")] == ["hello"]
    got = core.read_events("s1")
    assert [e["type"] for e in got["events"]] == ["queued"] and got["replay_complete"] and got["next"] == 1
    threading.Timer(0.2, lambda: core.store.add_event("s1", (None, "note", {}))).start()
    t0 = time.monotonic()
    assert [e["type"] for e in core.read_events("s1", got["next"], wait=5)["events"]] == ["note"] and time.monotonic() - t0 < 2
    host = Host()
    core.attach(host)
    core.submit_input("s1", "more", client_id="client-0002")
    assert host.calls[-1][:2] == ("send", "more")
    host.run_id = run = _run(core.store)
    _ask(core.store, "a1", run)
    snap = core.read_events("s1", 999)["snapshot"]
    assert snap["state"] == "requires_action" and [r["id"] for r in snap["requests"]] == ["a1"]
    assert {o["kind"] for o in snap["requests"][0]["options"]} == {"allow_once", "allow_always", "reject_once"}
    core.answer("a1", "once", by="cli")
    assert host.calls[-1] == ("settle", "a1", "approval", "once", "cli", None)
    assert core.cancel(run) and not core.cancel("nope")
    core.store.settle_request("a1", S.SELECTED, choice="once", by="cli")
    with pytest.raises(AlreadyAnswered):
        core.answer("a1", "deny", by="phone")
    core.close()


def test_a_closed_store_refuses(tmp_path):
    core = RuntimeCore(Store())
    core.close()
    with pytest.raises(StoreError):
        core.store.add_event("s1", (None, "note", {}))
    with pytest.raises(StoreError):
        core.store.rows("SELECT 1")
