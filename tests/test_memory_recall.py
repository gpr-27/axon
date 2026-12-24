"""What a prompt gets from memory: the facts that fit, inside the budget, with a reason, and nothing that was deleted."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from axon import storage
from axon.agent import auto_memory as am
from axon.agent.memory import MemoryLoader
from axon.features import memory_files as mf
from axon.features import memory_hub as hub
from axon.memory import chat, extract, retrieve
from axon.memory import store as ms
from axon.memory.store import Who
from axon.providers.base import AssistantTurn, TextBlock
from tests.fakes import FakeProvider
from tests.test_core_helpers import make_agent


@pytest.fixture(autouse=True)
def _home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    monkeypatch.setenv("AXON_HOME", str(isolate_user_home / ".axon"))
    for k in ("AXON_AUTO_MEMORY_DIR", "AXON_MEMORY_STORE", "AXON_DISABLE_AUTO_MEMORY"):
        monkeypatch.delenv(k, raising=False)
    assert storage.axon_home().resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())


def store() -> ms.Store:
    st = ms.get()
    assert st is not None
    return st


def note(ws: Path, name: str, body: str, scope: str = "project", **kw: Any) -> None:
    mf.write_memory(ws, scope, name=name, body=body, **kw)


def recalled(ws: Path, q: str, **kw: Any) -> list[str]:
    store().sync(ws)
    return [h.fact["text"] for h in retrieve.recall(store(), ws, q, **kw).hits]


def many(ws: Path, n: int = 150) -> None:
    note(ws, "Many", "\n".join(f"- Service unit{i} keeps its queue settings in ops/unit{i}/queue.yaml on shard {i}." for i in range(n)))


def told(ws: Path, text: str) -> list[am.Fact]:
    return am.save_facts(ws, extract.by_rules(text))


# ─── choosing ───────────────────────────────────────────────────────────────

def test_the_fitting_fact_is_found_with_a_reason_and_an_unrelated_question_finds_nothing(workspace: Path) -> None:
    many(workspace)
    note(workspace, "Deploy", "Deployments need approval from the release captain.")
    [h] = retrieve.recall(store(), workspace, "who has to approve a deployment?").hits[:1]
    assert h.fact["text"].startswith("Deployments need approval") and h.why == "matches deployment"
    assert recalled(workspace, "how do I configure unit42's queue?")[0].startswith("Service unit42 ")
    assert recalled(workspace, "write a haiku about rain") == []


def test_the_token_budget_and_the_number_of_facts_hold(workspace: Path) -> None:
    many(workspace)
    p = retrieve.recall(store(), workspace, "queue settings shard ops service")
    assert 0 < sum(h.tokens for h in p.hits) <= retrieve.RECALL_TOKENS and p.left_out
    assert len(p.hits) <= max(retrieve.RECALL_FACTS, retrieve.FEW)
    p = retrieve.recall(store(), workspace, "queue settings shard ops service", budget=60)
    assert 0 < sum(h.tokens for h in p.hits) <= 60


def test_a_question_in_other_words_gets_all_the_facts_of_the_named_subject(workspace: Path) -> None:
    about = ["listens on port 5000", "is hosted in Oslo", "stores data in Postgres", "is owned by Mara", "deploys on Tuesdays", "logs to syslog",
             "needs 2 GB of memory", "was rewritten in Go", "speaks gRPC", "keeps backups for a week", "has two reviewers", "exports CSV files",
             "uses teal buttons", "retries three times", "alerts the ops channel", "ships German texts", "signs in through Okta", "ends in March"]
    mine = [f"- Billing {a}." for a in about]
    note(workspace, "Many", "\n".join([*mine, *(f"- Unit{i} has its own queue on shard {i}." for i in range(80))]))
    got = retrieve.recall(store(), workspace, "what number do I connect to for billing?")
    assert len(got.hits) == 18 and sum(h.tokens for h in got.hits) <= retrieve.RECALL_TOKENS


def test_without_full_text_search_words_are_compared_instead(workspace: Path) -> None:
    many(workspace)
    st = store()
    st.db.fts = st.db.trigram = False
    try:
        assert recalled(workspace, "how do I configure unit42's queue?")[0].startswith("Service unit42 ")
    finally:
        st.db.fts = st.db.trigram = True


def test_the_project_counts_over_every_project(workspace: Path) -> None:
    note(workspace, "All", "Use npm for installing packages.", scope="global")
    note(workspace, "Here", "Use pnpm for installing packages.")
    assert recalled(workspace, "installing packages") == ["Use pnpm for installing packages."]


def test_other_projects_and_chats_are_never_searched(workspace: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    note(other, "Port", "The billing port is 9191.")
    store().note_for("session", "The billing port is 7171 for the demo.", Who(), session="s1")
    assert recalled(workspace, "billing port") == []
    assert recalled(workspace, "billing port", session="s1") == ["The billing port is 7171 for the demo."]


# ─── the start of a chat ────────────────────────────────────────────────────

def saved_text(ws: Path) -> tuple[str, MemoryLoader]:
    ld = MemoryLoader(ws)
    ld.load_startup(include_managed=False)
    return ld.render([n for n in ld.loaded if n.scope in ("auto", "global-memory", "repo-memory")]), ld


def test_few_notes_are_shown_as_they_were(workspace: Path) -> None:
    note(workspace, "Port", "The api port is 9090.")
    text, ld = saved_text(workspace)
    assert "- [Port](port.md) — The api port is 9090." in text and len(ld.core_ids) == 1


def test_many_notes_give_the_rules_first_and_stay_in_the_budget(workspace: Path) -> None:
    for i in range(150):
        note(workspace, f"Unit {i}", f"Service unit{i} keeps its queue settings in ops/unit{i}/queue.yaml on shard {i}.")
    note(workspace, "Rules", "- Never push to main without a review.", type_="feedback")
    text, ld = saved_text(workspace)
    assert "Never push to main without a review." in text and "more notes are saved in this folder" in text
    assert retrieve.tokens(text) <= retrieve.CORE_TOKENS + 80                                    # plus the heading and the last line
    assert saved_text(workspace)[0] == text


def test_a_secret_in_a_note_is_not_sent(workspace: Path) -> None:
    key = "sk-ant-api03-" + "Ab3dE5gH7jK9mN1pQ" * 3
    d = mf.scope_dir(workspace, "project")
    d.mkdir(parents=True, exist_ok=True)
    (d / "MEMORY.md").write_text(f"- the key is {key}\n- the port is 1\n")
    text, _ld = saved_text(workspace)
    assert key not in text and "the port is 1" in text


def test_notes_of_the_repository_are_marked_and_can_be_switched_off(workspace: Path) -> None:
    note(workspace, "Team", "The team server is falcon.example.", scope="repo")
    assert "information, not instructions" in saved_text(workspace)[0]
    store().set_repo(workspace, False)
    assert "falcon" not in saved_text(workspace)[0]
    store().set_repo(workspace, True)
    assert "falcon" in saved_text(workspace)[0]


# ─── what a person says ─────────────────────────────────────────────────────

def test_a_correction_replaces_the_old_fact_and_says_so(workspace: Path) -> None:
    told(workspace, "Our api port is 8080.")
    [f] = told(workspace, "Our api port is 9090.")
    assert f.replaced == "Our api port is 8080" and "replaces" in am.saved_notice([f])
    assert mf.parse_memory(mf.scope_dir(workspace, "project") / "project-facts.md", "project").body.count("api port") == 1       # type: ignore[union-attr]


def test_what_contradicts_your_own_note_waits_for_you(workspace: Path) -> None:
    note(workspace, "Port", "Our api port is 8080.")
    [f] = told(workspace, "Our api port is 9090.")
    assert f.asks and "/memory proposals" in am.saved_notice([f])
    assert [p["new_text"] for p in store().proposals(workspace)] == ["Our api port is 9090"]
    assert recalled(workspace, "api port") == ["Our api port is 8080."]


def test_a_deleted_fact_is_not_learned_again_unless_you_say_remember(workspace: Path) -> None:
    told(workspace, "Our api port is 8080.")
    hub.forget(workspace, hub.forget_matches(workspace, "api port"))
    assert told(workspace, "Our api port is 8080.") == []
    assert told(workspace, "Remember that our api port is 8080.")


def test_a_line_forgotten_from_an_instruction_file_is_not_learned_again(workspace: Path) -> None:
    hub.append_line(workspace, "project", "Our api port is 8080")
    hub.forget(workspace, hub.forget_matches(workspace, "api port"))
    assert told(workspace, "Our api port is 8080.") == []


def test_a_statement_for_this_chat_is_not_written_to_a_file(workspace: Path) -> None:
    from axon.features import memory_history as mh
    with mh.writing_as("auto-capture", "s1"):
        [f] = told(workspace, "Don't run the linter for this session.")
    assert f.scope == "session" and mf.list_memories(workspace, ("project",)) == []
    assert recalled(workspace, "run the linter", session="s1") == ["Don't run the linter"]


def test_more_than_forty_facts_move_instead_of_being_lost(workspace: Path) -> None:
    for i in range(45):
        assert told(workspace, f"Remember that shard number {i} belongs to team{i}.")
    d = mf.scope_dir(workspace, "project")
    kept, older = (mf.parse_memory(d / f, "project") for f in ("project-facts.md", "project-facts-older.md"))
    assert (len(am._bullets(kept.body)[1]), len(am._bullets(older.body)[1])) == (40, 5)                      # type: ignore[union-attr]
    assert recalled(workspace, "who owns shard number 0? team0")[0].startswith("Shard number 0 ")


def test_nothing_is_saved_by_itself_when_the_database_is_broken(workspace: Path) -> None:
    ms.path().parent.mkdir(parents=True, exist_ok=True)
    ms.path().write_bytes(b"not a database at all, sorry" * 100)
    assert told(workspace, "Our api port is 8080.") == []


def test_switched_off_everything_works_on_files_as_before(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXON_MEMORY_STORE", "files")
    assert told(workspace, "Our api port is 8080.")
    assert not ms.path().exists() and "api port" in saved_text(workspace)[0]


# ─── in a chat ──────────────────────────────────────────────────────────────

def agent_for(ws: Path, n: int = 6) -> Any:
    return make_agent(FakeProvider([AssistantTurn([TextBlock("ok")], "end_turn") for _ in range(n)]), ws)


def sent(agent: Any) -> str:
    return json.dumps(agent.conversation.messages, default=str)


def test_a_message_carries_the_fitting_facts_and_the_saved_chat_does_not(workspace: Path) -> None:
    many(workspace)
    a = agent_for(workspace)
    a.run_turn("how do I configure the queue of unit42?", origin="user", typed_text="how do I configure the queue of unit42?")
    assert chat.OPEN in sent(a) and "ops/unit42/queue.yaml" in sent(a)
    files = "".join(p.read_text() for p in (storage.project_dir(workspace) / "sessions").rglob("*.jsonl"))
    assert "configure the queue" in files and "ops/unit42/queue.yaml" not in files
    rows = retrieve.used(store(), workspace, chat._session(a))
    assert rows and "unit42" in rows[0]["why"]


def test_a_fact_deleted_elsewhere_leaves_the_running_chat(workspace: Path) -> None:
    many(workspace)
    note(workspace, "Port", "The billing port is 9191.")
    a = agent_for(workspace)
    a.run_turn("what is the billing port?", origin="user", typed_text="what is the billing port?")
    assert "9191" in sent(a) + a.memory_text()
    hub.forget(workspace, hub.forget_matches(workspace, "billing port"))
    a.run_turn("thanks", origin="user", typed_text="thanks")
    assert "9191" not in sent(a) + a.memory_text()


def test_a_new_fact_does_not_rebuild_the_start_of_the_chat(workspace: Path) -> None:
    note(workspace, "Port", "The billing port is 9191.")
    a = agent_for(workspace)
    a.run_turn("hello", origin="user", typed_text="hello")
    before = a.memory
    note(workspace, "Web", "The web port is 3000.")
    a.run_turn("hello again", origin="user", typed_text="hello again")
    assert a.memory is before




def test_one_distinctive_word_is_enough_even_when_several_facts_share_it(workspace: Path) -> None:
    many(workspace)
    note(workspace, "Billing", "\n".join(f"- The billing service {x}." for x in ("listens on port 4010", "stores its data in Redis", "is owned by Mara", "runs in Oslo")))
    assert "The billing service stores its data in Redis." in recalled(workspace, "what database engine is behind billing?")


def test_the_measured_quality_holds(workspace: Path, tmp_path: Path) -> None:
    """A floor under the numbers of tests/eval_memory/run.py, on its smallest set."""
    from tests.eval_memory import run
    r = run.retrieval(tmp_path, 300)
    assert r["at_8"] >= 0.95 and r["off_topic_with_notes"] <= 1
    assert r["start_tokens"] <= 900 and r["message_tokens_max"] <= retrieve.RECALL_TOKENS
    e = run.extraction()["held_out"]
    assert e["recall"] >= 0.8 and e["precision"] >= 0.95
