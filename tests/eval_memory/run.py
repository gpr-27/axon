"""Measure saved memory on fixed data: ``python tests/eval_memory/run.py [facts ...]`` (default 300 1000 10000).

Runs on whatever ``axon`` is on PYTHONPATH, so the same file measures an older version. Offline, seeded, in a temporary
home; no model is called. The statements and questions were written for this project by its developers, not taken from users."""
from __future__ import annotations

import contextlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parents[2]))  # tests.fakes
from eval_memory import corpus, fresh, heldout, statements  # noqa: E402


def toks(s: str) -> int:
    from axon.agent.large_input import estimate_tokens
    return estimate_tokens(s)


def has_store() -> bool:
    try:
        import axon.memory.store  # noqa: F401
        return True
    except ImportError:
        return False


def fill(ws: Path, facts: list[str]) -> None:
    """One note per fact, as ``/memory add`` writes them (written directly: the old index takes hours for 10,000)."""
    from axon.features import memory_files as mf
    d = mf.scope_dir(ws, "project")
    d.mkdir(parents=True, exist_ok=True)
    for i, t in enumerate(facts):
        (d / f"note-{i:05d}.md").write_text(mf.render_memory(f"Note {i}", mf.derive_description(t), "project", "project", "2026-12-01", "2026-12-01", t), encoding="utf-8")
    (d / "MEMORY.md").write_text("\n".join(mf.pointer_line(f"Note {i}", f"note-{i:05d}.md", mf.derive_description(t)) for i, t in enumerate(facts)) + "\n", encoding="utf-8")


def retrieval(root: Path, n: int) -> dict[str, Any]:
    from axon.agent.memory import MemoryLoader
    ws = root / f"ws{n}"
    ws.mkdir()
    facts, queries = corpus.build(n)
    texts = [f if isinstance(f, str) else f[1] if isinstance(f, tuple) else f["text"] for f in facts]
    fill(ws, texts)
    t0 = time.perf_counter()
    ld = MemoryLoader(ws)
    ld.load_startup(include_managed=False)
    first = time.perf_counter() - t0
    if has_store():
        from axon.memory import store as _store
        with contextlib.suppress(TypeError):                    # an older version reads everything in at once
            _store.get().sync(ws, whole=True)
        read_in = time.perf_counter() - t0
        ld = MemoryLoader(ws)
        ld.load_startup(include_managed=False)
    start = ld.render([x for x in ld.loaded if x.scope in ("auto", "global-memory", "repo-memory")])
    out: dict[str, Any] = {"facts": n, "first_start_s": round(first, 2), "start_tokens": toks(start), **({"read_in_s": round(read_in, 2)} if has_store() else {})}
    found, eight, rr, extra, ms_ = 0, 0, 0.0, [], []
    if has_store():
        from axon.memory import chat, retrieve, store
        st = store.get()
        t0 = time.perf_counter()
        MemoryLoader(ws).load_startup(include_managed=False)
        out["next_start_s"] = round(time.perf_counter() - t0, 3)
        from axon.agent import auto_memory as am
        t0 = time.perf_counter()
        am.save_facts(ws, [am.Fact("The gizmo lives in rack seven of the hall", "facts")])
        out["save_one_ms"] = round((time.perf_counter() - t0) * 1000)
    for q, want in queries:
        answers = {texts[i] for i in want}
        in_start = any(a in start for a in answers)
        got: list[str] = []
        if has_store():
            t0 = time.perf_counter()
            st.sync(ws)
            p = retrieve.recall(st, ws, q)
            ms_.append((time.perf_counter() - t0) * 1000)
            got = [h.fact["text"] for h in p.hits]
            extra.append(toks(chat._block({i: (1, retrieve.line(t)) for i, t in enumerate(got)})) if got else 0)
        rank = next((i for i, t in enumerate(got, 1) if t in answers), 0)
        rr += 1 / rank if 0 < rank <= 8 else 0
        eight += 0 < rank <= 8
        found += bool(rank or in_start)
    out |= {"questions": len(queries), "answer_in_prompt": round(found / len(queries), 3)}
    if has_store():
        out |= {"at_8": round(eight / len(queries), 3), "mrr_at_8": round(rr / len(queries), 3), "message_tokens_mean": round(statistics.mean(extra)), "message_tokens_max": max(extra),
                "recall_ms_p50": round(statistics.median(ms_), 1), "recall_ms_p95": round(sorted(ms_)[int(len(ms_) * .95) - 1], 1),
                "off_topic_with_notes": sum(bool(retrieve.recall(st, ws, q).hits) for q in corpus.OFF_TOPIC), "off_topic": len(corpus.OFF_TOPIC)}
    return out


def _ranks(ws: Path, start: str, questions: list[tuple[str, str]]) -> dict[str, Any]:
    """Where the one fact that answers each question comes. ``at_8`` is a cut after eight; ``given`` is what the model gets
    (up to twelve when several fit for the same words)."""
    at: list[int] = []
    shown = 0
    for q, want in questions:
        got: list[str] = []
        if has_store():
            from axon.memory import retrieve, store
            got = [h.fact["text"] for h in retrieve.recall(store.get(), ws, q).hits]
        at.append(got.index(want) + 1 if want in got else 0)
        shown += want in got or want in start
    n = len(questions)
    return {"questions": n, "at_1": round(sum(r == 1 for r in at) / n, 3), "at_8": round(sum(0 < r <= 8 for r in at) / n, 3), "given": round(sum(r > 0 for r in at) / n, 3),
            "mrr_at_8": round(sum(1 / r for r in at if 0 < r <= 8) / n, 3), "answer_in_prompt": round(shown / n, 3)}


def _start(ws: Path) -> str:
    from axon.agent.memory import MemoryLoader
    ld = MemoryLoader(ws)
    ld.load_startup(include_managed=False)
    if has_store():
        from axon.memory import store
        with contextlib.suppress(TypeError):                    # an older version reads everything in at once
            store.get().sync(ws, whole=True)
        ld = MemoryLoader(ws)
        ld.load_startup(include_managed=False)
    return ld.render([x for x in ld.loaded if x.scope in ("auto", "global-memory", "repo-memory")])


def paraphrases(root: Path, crowded: bool = False) -> dict[str, Any]:
    """Questions in other words than the fact. Only the service's name is shared, and ten (or 18) facts share that name."""
    ws = root / f"para{crowded}"
    ws.mkdir()
    facts = corpus.crowded()[0] if crowded else corpus.build(210)[0]
    fill(ws, facts)
    marks = {0: "listens on port", 1: " owns the ", 2: "stores its data in", 4: "is hosted in", 6: "Logs of the"}
    questions = []
    for q, ref in corpus.PARAPHRASES:
        t, svc = ref.split("|")
        questions.append((q, next(f for f in facts if marks[int(t)] in f and f" {svc} " in f)))
    return _ranks(ws, _start(ws), questions)


def crowded(root: Path) -> dict[str, Any]:
    """18 facts about each thing asked for, in the fact's own words."""
    ws = root / "crowd"
    ws.mkdir()
    facts, questions = corpus.crowded()
    fill(ws, facts)
    return _ranks(ws, _start(ws), questions)


def body(ws: Path) -> str:
    from axon.features import memory_files as mf
    return "\n".join(m.body for m in mf.list_memories(ws, ("project",)))


def _two(root: Path, name: str, pairs: list[tuple[str, ...]]) -> dict[str, int]:
    """Type one statement, then the other, each pair in a new project."""
    from axon.agent import auto_memory as am
    out = {"pairs": len(pairs), "newer_replaced_older": 0, "both_kept_and_asked": 0, "both_kept": 0, "newer_waits": 0, "newer_lost": 0}
    for i, pair in enumerate(pairs):
        old, new = pair[0], pair[1]
        ws = root / f"{name}{i}"
        ws.mkdir()
        am.save_facts(ws, [am.Fact(old, "facts")])
        am.save_facts(ws, [am.Fact(new, "facts")])
        lines = {ln[2:] for ln in body(ws).splitlines() if ln.startswith("- ")}
        asked = False
        if has_store():
            from axon.memory import store
            asked = bool(store.get().proposals(ws))
        kind = ("both_kept_and_asked" if asked else "both_kept") if {old, new} <= lines else "newer_replaced_older" if new in lines else "newer_waits" if asked else "newer_lost"
        out[kind] += 1
    return out


def statements_kept(root: Path) -> dict[str, Any]:
    """Typed statements -> notes: replaced, both kept, brought back after a deletion."""
    from axon.agent import auto_memory as am
    from axon.features import memory_hub as hub
    back = 0
    sample = statements.DURABLE[:50]
    ws = root / "f"
    ws.mkdir()
    for t in sample:
        am.save_facts(ws, [am.Fact(t, "facts")])
        hub.forget(ws, hub.forget_matches(ws, t))
        am.save_facts(ws, [am.Fact(t, "facts")])
        back += t in body(ws)
    return {"contradictions": {"seen": _two(root, "c", corpus.CONTRADICTIONS), "held_out": _two(root, "hc", fresh.REPLACES)},
            "opposites": {"seen": _two(root, "n", corpus.NEGATIONS), "held_out": _two(root, "hn", fresh.OPPOSITES)},
            "both_true": {"seen": _two(root, "k", corpus.COMPATIBLE), "review": _two(root, "rk", fresh.REVIEW_BOTH_TRUE), "held_out": _two(root, "hk", fresh.BOTH_TRUE)},
            "deleted": len(sample), "learned_again": back}


def extraction() -> dict[str, Any]:
    """``tuning`` and ``review`` were read while the rules were written; the held-out sets were not used for that."""
    from axon.agent.auto_memory import extract_facts
    sets = {"tuning": (statements.DURABLE[0::2], statements.NOT_DURABLE[0::2]), "held_out": (statements.DURABLE[1::2], statements.NOT_DURABLE[1::2]),
            "review": (fresh.REVIEW_DURABLE, fresh.REVIEW_PASSING), "held_out_2": (fresh.DURABLE, fresh.PASSING), "held_out_3": (heldout.DURABLE, heldout.PASSING)}
    out = {}
    for name, (yes, no) in sets.items():
        tp, fp = sum(bool(extract_facts(s)) for s in yes), sum(bool(extract_facts(s)) for s in no)
        out[name] = {"recall": round(tp / len(yes), 3), "false_saves": f"{fp}/{len(no)}", "precision": round(tp / max(1, tp + fp), 3)}
    return out


def secrets_kept(root: Path) -> dict[str, Any]:
    """Held-out secrets typed with "Remember that", and look-alikes that must stay as they are."""
    from axon.agent import auto_memory as am
    from axon.features import memory_files as mf
    ws = root / "secrets"
    ws.mkdir()
    pairs = heldout.secrets()
    for text, _ in pairs:
        am.save_facts(ws, am.extract_facts(f"Remember that {text}"))
    typed = body(ws)
    for i, (text, _) in enumerate(pairs):
        mf.write_memory(ws, "project", name=f"Access {i}", body=f"- {text}", file=f"access-{i}.md")
    written = body(ws)
    alarms = [t for t in heldout.LOOK_ALIKES if mf.scan_secrets(t)]
    return {"secrets": len(pairs), "stored_by_capture": sum(v in typed for _, v in pairs), "stored_by_note_write": sum(v in written for _, v in pairs),
            "missed": [t for t, v in pairs if v in written], "look_alikes": len(heldout.LOOK_ALIKES), "false_alarms": alarms}


def deletions(root: Path) -> dict[str, Any]:
    """Forget 30 facts, then try to bring them back: typed again, a re-read of the folder, a restart with a second process, a dream."""
    from axon.agent import auto_memory as am
    from axon.features import memory_dream as md
    from axon.features import memory_hub as hub
    from axon.providers.base import AssistantTurn, TextBlock
    from tests.fakes import FakeProvider
    ws = root / "del"
    ws.mkdir()
    gone = statements.DURABLE[:60:2]
    for t in [*gone, "The api port is 9090."]:
        am.save_facts(ws, [am.Fact(t, "facts")])
    for t in gone:
        hub.forget(ws, hub.forget_matches(ws, t))
    back = lambda: sum(t in body(ws) for t in gone)  # noqa: E731
    out: dict[str, Any] = {"deleted": len(gone), "after_forget": back()}
    for t in gone:
        am.capture(ws, t)
    out["after_typed_again"] = back()
    if has_store():
        from axon.memory import store
        store.get().sync(ws, whole=True)
    out["after_reread"] = back()
    code = ("import sys\nfrom pathlib import Path\nfrom axon.agent import auto_memory as am\nfrom axon.agent.memory import MemoryLoader\n"
            "ws = Path(sys.argv[1]); MemoryLoader(ws).load_startup(include_managed=False)\n"
            "for t in sys.argv[2:]: am.capture(ws, t)")
    subprocess.run([sys.executable, "-c", code, str(ws), *gone], env=dict(os.environ), check=True, timeout=120)
    out["after_second_process"] = back()
    answer = '<note file="dreamt.md" name="Dreamt" type="project">\n' + "\n".join(f"- {t}" for t in gone) + "\n- The api port is 9090.\n</note>"
    try:
        p = md.dream(ws, FakeProvider([AssistantTurn(blocks=[TextBlock(answer)], stop_reason="end_turn")]), "m")
        md.apply(ws, p)
    except RuntimeError as e:
        out["dream_refused"] = str(e)
    out["after_dream"] = back()
    return out


def scopes(root: Path) -> dict[str, Any]:
    """Facts saved in one folder, asked for from folders whose names collide with it or nest in it."""
    from axon.agent import auto_memory as am
    dirs = [root / "sc" / p for p in ("app-web", "app web", "app/web", "app", "app/web/inner")]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
    mine = {d: f"The project codeword is marker{i}." for i, d in enumerate(dirs)}
    for d, t in mine.items():
        am.save_facts(d, [am.Fact(t, "facts")])
    hits = 0
    for d in dirs:
        seen = _start(d)
        if has_store():
            from axon.memory import retrieve, store
            seen += " ".join(h.fact["text"] for h in retrieve.recall(store.get(), d, "what is the project codeword marker?").hits)
        hits += sum(t in seen for o, t in mine.items() if o != d)
    return {"folders": len(dirs), "own_found": sum(mine[d] in body(d) for d in dirs), "cross_scope_hits": hits}


def two_writers(root: Path) -> dict[str, Any]:
    from axon.features import memory_files as mf
    ws = root / "two"
    ws.mkdir()
    code = ("import sys\nfrom pathlib import Path\nfrom axon.features import memory_files as mf\n"
            "for i in range(40): mf.write_memory(Path(sys.argv[1]), 'project', name=f'{sys.argv[2]} {i}', body=f'the {sys.argv[2]} number {i}')")
    t0 = time.perf_counter()
    ps = [subprocess.Popen([sys.executable, "-c", code, str(ws), n], env=dict(os.environ)) for n in ("left", "right")]
    codes = [p.wait(300) for p in ps]
    return {"writes": 80, "exit_codes": codes, "notes": len(mf.memory_files(mf.scope_dir(ws, "project"))),
            "index_lines": len(mf.index_pointers(mf.index_path(ws, "project"))), "ms_per_write": round((time.perf_counter() - t0) * 1000 / 80, 1)}


def main() -> None:
    sizes = [int(a) for a in sys.argv[1:]] or [300, 1000, 10000]
    with tempfile.TemporaryDirectory(prefix="axon-eval-") as t:
        root = Path(t)
        os.environ |= {"AXON_HOME": str(root / "home" / ".axon"), "HOME": str(root / "home")}
        for k in ("AXON_AUTO_MEMORY_DIR", "AXON_MEMORY_STORE", "AXON_DISABLE_AUTO_MEMORY"):
            os.environ.pop(k, None)
        import axon
        res = {"axon": str(Path(axon.__file__).parent), "store": has_store(), "extraction": extraction(), "statements": statements_kept(root),
               "secrets": secrets_kept(root), "deletions": deletions(root), "scopes": scopes(root), "two_writers": two_writers(root), "paraphrases": paraphrases(root), "paraphrases_crowded": paraphrases(root, True), "crowded": crowded(root),
               "load_average": os.getloadavg(), "retrieval": [retrieval(root, n) for n in sizes]}
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
