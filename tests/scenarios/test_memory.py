"""Memory through the real program: S5 (create, retrieve, change, delete), S6 (at once), S7 (projects apart), D (all clients)."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest
from rig import by_word, wait

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX only")


def _prompt_of(env, fake_llm, workspace=None) -> str:
    """The system prompt of a new process: what a later conversation is told."""
    before = len(fake_llm.completion_requests())
    r = env.run(["-p", "hello"], cwd=workspace)
    assert r.code == 0, r
    req = fake_llm.completion_requests()[before]
    return req.system_text + str(req.messages)


def test_s5_memory_create_read_change_delete(axon_env, fake_llm):
    r = axon_env.run(["-p", "/memory add --project The release day is Thursday."])
    assert r.code == 0, r
    assert "release day is Thursday" in _prompt_of(axon_env, fake_llm), r
    r = axon_env.run(["-p", "/memory edit 1 The release day is Monday."])            # note 1 of the list
    assert r.code == 0 and "Updated memory" in r.output, r
    told = _prompt_of(axon_env, fake_llm)
    assert "release day is Monday" in told and "release day is Thursday" not in told, r
    r = axon_env.run(["-p", "/memory forget release day --yes"])
    told = _prompt_of(axon_env, fake_llm)
    assert "release day is" not in told, r


def test_s6_many_processes_remember_at_once_and_nothing_is_lost(axon_env, fake_llm):
    axon_env.trust(axon_env.workspace)
    words = [f"Service {n} listens on port {9100 + n}." for n in range(8)]
    procs = [subprocess.Popen([sys.executable, "-m", "axon", "-p", f"/memory add --project {w}"], env=axon_env.env, cwd=axon_env.workspace,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for w in words]
    said = [p.communicate(timeout=120)[0].decode() for p in procs]
    assert [p.returncode for p in procs] == [0] * len(procs), said
    told = _prompt_of(axon_env, fake_llm)
    assert not [w for w in words if w[:-1] not in told], told[-3000:]


def test_s7_one_projects_memory_stays_in_it(axon_env, fake_llm, tmp_path):
    other = tmp_path / "other-project"
    other.mkdir()
    for scope, fact in (("--project", "The billing key lives in vault A."), ("--repo", "Tabs are two spaces here.")):
        r = axon_env.run(["-p", f"/memory add {scope} {fact}"])
        assert r.code == 0, r
    r = axon_env.run(["-p", "# local The staging host is blue-7."])
    assert r.code == 0, r
    mine = _prompt_of(axon_env, fake_llm)
    assert "vault A" in mine and "two spaces" in mine, mine[-3000:]
    theirs = _prompt_of(axon_env, fake_llm, other)
    assert not [f for f in ("vault A", "two spaces", "blue-7") if f in theirs]


def test_s28_d_a_decision_is_the_same_on_every_client(svc, fake_llm):
    """Saved in the terminal, read on the phone, changed in the desktop page, seen by phone, terminal and a new process."""
    fake_llm.default_script = by_word()
    svc.start()
    term, out = svc.terminal()
    term.line("/memory add --project Decision: the queue is SQLite.")
    wait(lambda: "queue is SQLite" in out.getvalue(), "the confirmation")
    phone = svc.phone()
    sid = term.session

    def phone_says(text):
        before = len(fake_llm.completion_requests())
        st, got = phone.send(sid, text)
        assert st == 200, got
        wait(lambda: len(fake_llm.completion_requests()) > before and not phone.state(sid)["busy"], "the turn")
        req = fake_llm.completion_requests()[-1]
        return req.system_text + str(req.messages)

    assert "queue is SQLite" in phone_says("what did we decide?")
    assert phone.send(sid, "/memory edit 1 the phone's own words")[0] == 403          # memory is managed on the computer
    svc.client.post("/api/chat/send", {"session": sid, "text": "/memory edit 1 Decision: the queue is Postgres."})   # the desktop page
    wait(lambda: not svc.state(sid)["busy"], "the command")
    said = phone_says("what is it now?")
    assert "queue is Postgres" in said
    new_term, _ = svc.terminal()
    new_term.line("and now?")
    wait(lambda: any("and now?" in str(r.messages) for r in fake_llm.completion_requests()), "the request")
    req = next(r for r in fake_llm.completion_requests() if "and now?" in str(r.messages))
    told = req.system_text + str(req.messages)
    assert "queue is Postgres" in told and "queue is SQLite" not in told, told[-2000:]
    latest = _prompt_of(svc.env, fake_llm)
    assert "queue is Postgres" in latest and "queue is SQLite" not in latest
