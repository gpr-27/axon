"""One writer per session, everywhere: the store, the SDK and `axon serve` never write a session another live process
holds, Stop ends silent work, and a lease does not outlive its session."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

import pytest

from axon.features import sdk
from axon.features import server as srv
from axon.features.sdk import AxonOptions, AxonSession, SDKError, SessionInUseError, run
from axon.session import lease
from axon.session.lease import SessionBusyError
from axon.session.store import SessionStore
from fakes import FakeProvider, scripted

SRC = str(Path(lease.__file__).resolve().parents[2])
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX processes and permissions")


@pytest.fixture(autouse=True)
def axon_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "axon_home"
    monkeypatch.setenv("AXON_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return home


class Child:
    """Another Axon process with one session store, driven one line of Python at a time."""

    CODE = ("import sys\nfrom pathlib import Path\nfrom axon.session.store import SessionStore\n"
            "store = SessionStore(Path(sys.argv[1]))\nprint('ready', flush=True)\n"
            "for line in sys.stdin:\n"
            "    try:\n        print(repr(eval(line)), flush=True)\n"
            "    except Exception as e:\n        print(type(e).__name__ + ': ' + str(e), flush=True)\n")

    def __init__(self, workspace: Path) -> None:
        self.proc = subprocess.Popen([sys.executable, "-c", self.CODE, str(workspace)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": SRC})
        assert self.proc.stdout is not None and self.proc.stdout.readline().strip() == "ready"

    def do(self, line: str) -> str:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline().strip()

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait()
        for pipe in (self.proc.stdin, self.proc.stdout):
            if pipe is not None:
                pipe.close()


@pytest.fixture
def other(workspace: Path) -> Iterator[Child]:
    child = Child(workspace)
    yield child
    child.stop()


def _opts(workspace: Path, *turns: Any, **kw: Any) -> AxonOptions:
    return AxonOptions(workspace=workspace, model="claude-sonnet-4-5", provider_instance=FakeProvider(list(turns)), **kw)


def _saved_session(workspace: Path) -> tuple[str, Path]:
    """A session with one finished turn, closed again. Returns its id and transcript."""
    with AxonSession(_opts(workspace, *scripted("first answer"))) as s:
        sid = s.run("first question").session_id
        return sid, s.agent.session.active_file


def _record(folder: Path, **changes: Any) -> None:
    """Take the lease for real, then change some of what was written."""
    assert lease.acquire(folder) is not None
    path = folder / lease.LEASE_FILE
    info = {**json.loads(path.read_text()), **changes}
    path.write_text(json.dumps({k: v for k, v in info.items() if v is not None}))


def _gone(pid: int, within: float = 2.0) -> bool:
    end = time.time() + within
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def _wait_for(check: Any, within: float = 10.0) -> Any:
    end = time.time() + within
    while time.time() < end:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out")


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc
    proc.kill()
    proc.wait()


@pytest.fixture
def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    return proc.pid


# ─── which leases count as live ──────────────────────────────────────────────

def test_dead_holder_is_free_after_the_host_was_renamed(tmp_path: Path, dead_pid: int) -> None:
    if not lease.machine_id():
        pytest.skip("this system has no machine id")
    _record(tmp_path, pid=dead_pid, host="name-before-the-rename")
    assert lease.holder(tmp_path) is None and lease.acquire(tmp_path) is not None


def test_live_holder_keeps_it_after_the_host_was_renamed(tmp_path: Path, sleeper: subprocess.Popen) -> None:
    if not lease.machine_id():
        pytest.skip("this system has no machine id")
    _record(tmp_path, pid=sleeper.pid, host="name-before-the-rename", process_start=None)
    assert lease.holder(tmp_path)["pid"] == sleeper.pid and lease.acquire(tmp_path) is None


def test_another_machine_with_the_same_name_counts_as_live(tmp_path: Path, dead_pid: int) -> None:
    _record(tmp_path, pid=dead_pid, machine="another-machine")
    assert lease.acquire(tmp_path) is None


def test_same_pid_on_another_machine_is_not_this_process(tmp_path: Path) -> None:
    _record(tmp_path, host="elsewhere", machine="another-machine")
    assert lease.holder(tmp_path)["pid"] == os.getpid() and lease.acquire(tmp_path) is None


def test_a_reused_pid_does_not_keep_the_lease(tmp_path: Path, sleeper: subprocess.Popen) -> None:
    if lease.process_start(sleeper.pid) is None:
        pytest.skip("process start times are not available here")
    _record(tmp_path, pid=sleeper.pid, process_start="started-some-other-time")
    assert lease.holder(tmp_path) is None and lease.acquire(tmp_path) is not None


def test_process_start_is_stable_and_differs_between_processes(sleeper: subprocess.Popen) -> None:
    mine = lease.process_start(os.getpid())
    if mine is None:
        pytest.skip("process start times are not available here")
    assert lease.process_start(os.getpid()) == mine
    assert lease.process_start(sleeper.pid) != mine
    assert abs(mine.epoch - time.time()) < 86_400


def test_unknown_start_time_falls_back_to_the_pid(tmp_path: Path, sleeper: subprocess.Popen, dead_pid: int,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lease, "process_start", lambda _pid: None)
    _record(tmp_path, pid=sleeper.pid, process_start="anything")
    assert lease.holder(tmp_path) is not None
    (tmp_path / lease.LEASE_FILE).unlink()
    _record(tmp_path, pid=dead_pid, process_start="anything")
    assert lease.holder(tmp_path) is None


def test_no_machine_id_falls_back_to_the_host_name(tmp_path: Path, dead_pid: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lease, "machine_id", lambda: "")
    _record(tmp_path, pid=dead_pid)
    assert lease.holder(tmp_path) is None
    _record(tmp_path, pid=dead_pid, host="elsewhere")
    assert lease.holder(tmp_path) is not None


def test_a_lease_of_the_previous_version_is_understood(tmp_path: Path, sleeper: subprocess.Popen, dead_pid: int) -> None:
    def old(pid: int, started: float) -> None:
        (tmp_path / lease.LEASE_FILE).write_text(json.dumps(
            {"pid": pid, "host": socket.gethostname(), "owner": "terminal", "started": started}))
    old(sleeper.pid, time.time())
    assert lease.holder(tmp_path)["pid"] == sleeper.pid and lease.acquire(tmp_path) is None
    old(dead_pid, time.time())
    assert lease.holder(tmp_path) is None
    if lease.process_start(sleeper.pid) is not None:
        old(sleeper.pid, time.time() - 86_400)         # held since yesterday by a pid that started a moment ago
        assert lease.holder(tmp_path) is None


@posix_only
def test_an_ended_but_unreaped_process_is_not_live(tmp_path: Path) -> None:
    if lease.process_start(os.getpid()) is None:
        pytest.skip("process states are not available here")
    proc = subprocess.Popen(["true"])
    try:
        _record(tmp_path, pid=proc.pid, process_start=None)
        assert _wait_for(lambda: lease.holder(tmp_path) is None, within=5)
    finally:
        proc.wait()


def test_two_users_in_one_process_release_separately(tmp_path: Path) -> None:
    a, b = lease.acquire(tmp_path), lease.acquire(tmp_path)
    a.release()
    a.release()                                         # a second release changes nothing
    assert lease.holder(tmp_path) is not None
    b.release()
    assert lease.holder(tmp_path) is None


# ─── the store ───────────────────────────────────────────────────────────────

def test_store_refuses_to_append_to_a_session_another_process_holds(workspace: Path, other: Child) -> None:
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    before = transcript.read_bytes()
    store = SessionStore(workspace)
    store.open(sid)                                     # a caller that never looks at `conflict`
    with pytest.raises(SessionBusyError) as e:
        store.append_user("from the wrong process")
    assert e.value.holder["pid"] == other.proc.pid and e.value.session_id == sid
    assert str(other.proc.pid) in str(e.value)
    assert transcript.read_bytes() == before
    assert other.do("store.append_user('still mine')") == "None"


def test_store_with_its_own_folder_is_refused_too(workspace: Path, other: Child) -> None:
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    store = SessionStore(workspace, session_dir=transcript.parent.parent)
    store.open(sid)
    with pytest.raises(SessionBusyError):
        store.append_user("x")


def test_renaming_a_session_that_is_open_elsewhere_still_works(workspace: Path, other: Child) -> None:
    sid, _ = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    store = SessionStore(workspace)
    store.rename_session("New name", sid)
    assert store.star_session(sid) is True
    assert any(m.first_prompt == "New name" and m.is_starred for m in store.list_recent())


def test_take_over_moves_the_session_here(workspace: Path, other: Child) -> None:
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    assert other.do("store.append_user('before')") == "None"
    store = SessionStore(workspace)
    store.open(sid)
    assert store.take_over()["pid"] == other.proc.pid and store.conflict is None
    store.append_user("after")
    assert other.do("store.append_user('too late')").startswith("SessionBusyError")
    assert "after" in transcript.read_text() and "too late" not in transcript.read_text()


def test_a_session_changed_by_someone_else_must_be_opened_again(workspace: Path, other: Child) -> None:
    """The other process took the session over, added to it and left: this one's history is out of date."""
    sid, transcript = _saved_session(workspace)
    store = SessionStore(workspace)
    store.open(sid)
    other.do(f"store.open({sid!r})")
    other.do("store.take_over()")
    assert other.do("store.append_user('added elsewhere')") == "None"
    other.do("store.release()")
    with pytest.raises(SessionBusyError, match="changed"):
        store.append_user("on an old history")
    store.release()                                     # closing it does not make its history current either
    with pytest.raises(SessionBusyError, match="changed"):
        store.append_user("on an old history")
    assert "added elsewhere" in str(store.load(sid).messages)
    store.append_user("on the current history")
    assert "on the current history" in transcript.read_text()


def test_released_session_is_free_for_another_process_and_can_be_used_again(workspace: Path, other: Child) -> None:
    store = SessionStore(workspace)
    sid = store.open()
    store.append_user("one")
    store.release()
    assert other.do(f"store.open({sid!r}) and store.conflict") == "None"
    other.do("store.release()")
    store.append_user("two")
    other.do(f"store.open({sid!r})")
    assert str(os.getpid()) in other.do("store.conflict")


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores folder permissions")
def test_read_only_folder_never_blocks_a_session(workspace: Path, sleeper: subprocess.Popen) -> None:
    sid, transcript = _saved_session(workspace)
    folder = transcript.parent
    os.chmod(folder, 0o555)
    try:
        store = SessionStore(workspace)
        store.open(sid)
        assert store.conflict is None
        store.append_user("one")
        SessionStore(workspace, session_dir=folder.parent).rename_session("x", sid)   # the size changes behind its back
        store.append_user("two")
        store.release()
        store.append_user("two and a half")
        os.chmod(folder, 0o755)
        (folder / lease.LEASE_FILE).write_text(json.dumps({"pid": sleeper.pid, "host": socket.gethostname(),
                                                           "owner": "web", "started": time.time()}))
        os.chmod(folder, 0o555)
        with pytest.raises(SessionBusyError):
            store.append_user("no")
        store.take_over()                               # the lease cannot be replaced here, the choice still counts
        store.append_user("three")
    finally:
        os.chmod(folder, 0o755)
    assert [t in transcript.read_text() for t in ("one", "two", '"no"', "three")] == [True, True, False, True]


def test_two_old_flat_transcripts_in_one_folder_do_not_block_each_other(workspace: Path, axon_home: Path, other: Child) -> None:
    flat = axon_home / "sessions"
    flat.mkdir(parents=True, exist_ok=True)
    for sid in ("old_a", "old_b"):
        (flat / f"{sid}.jsonl").write_text(json.dumps({"type": "user_message", "timestamp": 1.0,
                                                       "data": {"role": "user", "content": sid}}) + "\n")
    late = Child(workspace)                             # started after the folder exists, so it reads it
    try:
        late.do("store.open('old_a')")
        store = SessionStore(workspace)
        store.open("old_b")
        assert store.conflict is None
        store.append_user("fine")
        store.open("old_a")
        assert store.conflict["pid"] == late.proc.pid
        assert {m.session_id for m in store.list_recent()} >= {"old_a", "old_b"}
    finally:
        late.stop()


# ─── the SDK ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["resume", "continue_session"])
def test_sdk_refuses_a_busy_session(workspace: Path, other: Child, how: str) -> None:
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    before = transcript.read_bytes()
    opts = _opts(workspace, *scripted("no"), **({"resume": sid} if how == "resume" else {"continue_session": True}))
    with pytest.raises(SessionInUseError) as e:
        run("x", opts)
    assert isinstance(e.value, SDKError) and e.value.session_id == sid and e.value.holder["pid"] == other.proc.pid
    assert "fork_if_busy" in str(e.value)
    assert opts.provider_instance.requests == [] and transcript.read_bytes() == before


def test_sdk_forks_a_busy_session_when_asked(workspace: Path, other: Child) -> None:
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    before = transcript.read_bytes()
    opts = _opts(workspace, *scripted("second answer"), resume=sid, fork_if_busy=True)
    res = run("second question", opts)
    assert res.session_id != sid and res.text == "second answer"
    assert "first question" in str(opts.provider_instance.requests[0]["messages"])
    assert transcript.read_bytes() == before
    copy = SessionStore(workspace).read_conversation(res.session_id)
    assert len(copy.messages) == 4


def test_fork_if_busy_keeps_a_free_session(workspace: Path) -> None:
    sid, _ = _saved_session(workspace)
    assert run("again", _opts(workspace, *scripted("ok"), resume=sid, fork_if_busy=True)).session_id == sid


def test_closing_an_sdk_session_releases_it(workspace: Path, other: Child) -> None:
    s = AxonSession(_opts(workspace, *scripted("hi")))
    sid = s.run("hello").session_id
    folder = s.agent.session.active_file.parent
    assert lease.holder(folder) is not None
    s.close()
    assert lease.holder(folder) is None
    assert other.do(f"store.open({sid!r}) and store.conflict") == "None"


def _silent_turn(workspace: Path) -> tuple[list[Any], Path]:
    pid_file = workspace / "child.pid"
    return scripted(("Bash", {"command": f"echo $$ > '{pid_file}'; exec sleep 30"}), "done"), pid_file


def _child_pid(pid_file: Path) -> int:
    """The command's pid once the shell tool is waiting for it (its output reader runs), not while it still starts it."""
    pid = int(_wait_for(lambda: pid_file.is_file() and pid_file.read_text().strip()))
    _wait_for(lambda: any(t.name == "bash-output" for t in threading.enumerate()))
    time.sleep(0.2)
    return pid


@posix_only
def test_cancel_stops_a_silent_command(workspace: Path) -> None:
    turns, pid_file = _silent_turn(workspace)
    s = AxonSession(_opts(workspace, *turns, mode="bypass"))
    box: dict[str, Any] = {}
    t = threading.Thread(target=lambda: box.update(res=s.run("go")), daemon=True)
    t.start()
    pid = _child_pid(pid_file)
    t0 = time.time()
    s.cancel()
    t.join(5)
    assert not t.is_alive() and time.time() - t0 < 2.0
    assert box["res"].stop_reason == "interrupted" and _gone(pid)
    s.agent.provider._turns = scripted("still usable")
    assert s.run("again").text == "still usable"
    s.close()


@posix_only
def test_close_waits_for_the_turn_before_ending_the_session(workspace: Path) -> None:
    turns, pid_file = _silent_turn(workspace)
    s = AxonSession(_opts(workspace, *turns, mode="bypass"))
    alive_at_end: list[bool] = []
    end_session = s.agent.end_session
    s.agent.end_session = lambda reason="exit": (alive_at_end.append(s._worker.is_alive()), end_session(reason))
    events = s.query("go")
    for ev in events:
        if ev["type"] == "tool_use":
            break
    pid = _child_pid(pid_file)
    t0 = time.time()
    s.close()
    assert time.time() - t0 < 2.0 and alive_at_end == [False] and _gone(pid)
    assert lease.holder(s.agent.session.active_file.parent) is None


def test_cancel_before_the_turn_starts_means_it_never_runs(workspace: Path) -> None:
    opts = _opts(workspace, *scripted("never"))
    with AxonSession(opts) as s:
        events = s.query("go")
        assert next(events)["type"] == "system"
        s.cancel()
        rest = list(events)
        assert [e["type"] for e in rest] == ["result"] and rest[0]["stop_reason"] == "interrupted"
        assert opts.provider_instance.requests == []
        assert s.run("again").text == "never"


def test_close_after_an_abandoned_query_does_not_fail(workspace: Path) -> None:
    s = AxonSession(_opts(workspace, *scripted("x")))
    events = s.query("go")
    next(events)
    events.close()
    s.close()


def test_a_worker_killed_by_a_late_cancel_still_ends_the_query(workspace: Path) -> None:
    """A cancel that lands after the turn's own handlers ends the thread without a result; the reader must not hang."""
    s = AxonSession(_opts(workspace, *scripted("x")))
    s._work = lambda *a: None                            # type: ignore[method-assign]
    box: dict[str, Any] = {}
    t = threading.Thread(target=lambda: box.update(ev=list(s.query("go"))), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive() and box["ev"][-1]["stop_reason"] == "interrupted"
    s.close()


# ─── axon serve ──────────────────────────────────────────────────────────────

@pytest.fixture
def live(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[srv.AxonServer, list[Any]]]:
    script: list[Any] = []
    real_build = sdk.build_agent

    def build(options: AxonOptions | None = None, *, on_event: Any = None) -> Any:
        options.provider_instance = FakeProvider(list(script))
        return real_build(options, on_event=on_event)

    monkeypatch.setattr(sdk, "build_agent", build)
    server = srv.make_server("127.0.0.1", 0, "s3cret", AxonOptions(workspace=workspace, model="claude-sonnet-4-5", mode="bypass"))
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield server, script
    server.shutdown()
    server.server_close()


def _post(server: srv.AxonServer, body: dict[str, Any]) -> tuple[int, bytes]:
    req = urllib.request.Request(server.url + "/v1/query", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer s3cret", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _raw(server: srv.AxonServer, body: dict[str, Any]) -> socket.socket:
    data = json.dumps(body).encode()
    sock = socket.create_connection(server.server_address[:2], timeout=20)
    sock.sendall(b"POST /v1/query HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer s3cret\r\n"
                 b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(data) + data)
    return sock


def _read_until(sock: socket.socket, marker: bytes) -> bytes:
    got = b""
    while marker not in got:
        chunk = sock.recv(65536)
        assert chunk, got
        got += chunk
    return got


@pytest.mark.parametrize("stream", [True, False])
def test_serve_answers_409_for_a_busy_session(workspace: Path, live: Any, other: Child, stream: bool) -> None:
    server, script = live
    sid, transcript = _saved_session(workspace)
    other.do(f"store.open({sid!r})")
    before = transcript.read_bytes()
    status, raw = _post(server, {"prompt": "x", "stream": stream, "options": {"resume": sid}})
    error = json.loads(raw)["error"]
    assert status == 409 and error["status"] == 409 and error["session_id"] == sid
    assert error["holder"]["pid"] == other.proc.pid and transcript.read_bytes() == before
    script[:] = scripted("copied")
    status, raw = _post(server, {"prompt": "x", "stream": False, "options": {"resume": sid, "fork_if_busy": True}})
    assert status == 200 and json.loads(raw)["result"]["session_id"] != sid and transcript.read_bytes() == before


@posix_only
def test_serve_refuses_a_second_query_on_a_running_session(workspace: Path, live: Any) -> None:
    server, script = live
    sid, _ = _saved_session(workspace)
    script[:], pid_file = _silent_turn(workspace)
    first = _raw(server, {"prompt": "go", "options": {"resume": sid}})
    pid = _child_pid(pid_file)
    status, raw = _post(server, {"prompt": "x", "stream": False, "options": {"resume": sid}})
    assert status == 409, raw
    script[:] = scripted("copied")
    status, raw = _post(server, {"prompt": "x", "stream": False, "options": {"resume": sid, "fork_if_busy": True}})
    assert status == 200 and json.loads(raw)["result"]["session_id"] != sid
    first.close()
    assert _gone(pid)
    script[:] = scripted("free again")
    _wait_for(lambda: _post(server, {"prompt": "x", "stream": False, "options": {"resume": sid}})[0] == 200)


def test_serve_reads_a_session_again_when_the_query_before_it_just_ended(workspace: Path, live: Any,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    server, script = live
    sid, _ = _saved_session(workspace)
    script[:] = scripted("ok")
    seen: list[Any] = []
    claim = server.claim

    def claim_late(session_id: str) -> bool:            # between loading and claiming, another query adds a turn
        store = SessionStore(workspace)
        store.open(sid)
        store.append_user("added in between")
        store.release()
        return claim(session_id)

    monkeypatch.setattr(server, "claim", claim_late)
    real_query = AxonSession.query
    monkeypatch.setattr(AxonSession, "query", lambda self, p: (seen.append(self.agent.provider), real_query(self, p))[1])
    assert _post(server, {"prompt": "x", "stream": False, "options": {"resume": sid}})[0] == 200
    assert "added in between" in str(seen[0].requests[0]["messages"])


@posix_only
@pytest.mark.parametrize("stream", [True, False])
def test_serve_cancels_when_the_client_leaves(workspace: Path, live: Any, stream: bool) -> None:
    server, script = live
    script[:], pid_file = _silent_turn(workspace)
    sock = _raw(server, {"prompt": "go", "stream": stream})
    pid = _child_pid(pid_file)
    sock.close()
    assert _gone(pid, within=2.0)
    slots = 4
    assert _wait_for(lambda: server.slots._value == slots, within=3)


@posix_only
def test_serve_sends_keepalives_and_serves_a_half_closed_client(workspace: Path, live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    server, script = live
    assert srv.KEEPALIVE_S == 10.0
    monkeypatch.setattr(srv, "KEEPALIVE_S", 0.3)
    script[:] = scripted(("Bash", {"command": "sleep 2"}), "finished")
    sock = _raw(server, {"prompt": "go"})
    sock.shutdown(socket.SHUT_WR)                       # "nothing more to send" is not the same as gone
    got = _read_until(sock, b"event: result")
    assert got.count(b": keepalive\n\n") >= 3 and b"finished" in got
    sock.close()
