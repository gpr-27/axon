"""Measure saved memory on fixed data: ``python tests/eval_memory/run.py [facts ...]`` (default 300 1000 10000).

Runs on whatever ``axon`` is on PYTHONPATH, so the same file measures an older version. Offline, seeded, in a temporary
home; no model is called. The statements and questions were written for this project by its developers, not taken from users."""
from __future__ import annotations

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
from eval_memory import corpus, statements  # noqa: E402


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
    start = ld.render([x for x in ld.loaded if x.scope in ("auto", "global-memory", "repo-memory")])
    out: dict[str, Any] = {"facts": n, "first_start_s": round(first, 2), "start_tokens": toks(start)}
    found, eight, rr, extra, ms_ = 0, 0, 0.0, [], []
    if has_store():
        from axon.memory import chat, retrieve, store
        st = store.get()
        t0 = time.perf_counter()
        MemoryLoader(ws).load_startup(include_managed=False)
        out["next_start_s"] = round(time.perf_counter() - t0, 3)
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
            extra.append(toks(chat._block({i: retrieve.line(t) for i, t in enumerate(got)})) if got else 0)
        rank = next((i for i, t in enumerate(got, 1) if t in answers), 0)
        rr += 1 / rank if rank else 0
        eight += bool(rank)
        found += bool(rank or in_start)
    out |= {"questions": len(queries), "answer_in_prompt": round(found / len(queries), 3)}
    if has_store():
        out |= {"recalled": round(eight / len(queries), 3), "mrr": round(rr / len(queries), 3), "message_tokens_mean": round(statistics.mean(extra)), "message_tokens_max": max(extra),
                "recall_ms_p50": round(statistics.median(ms_), 1), "recall_ms_p95": round(sorted(ms_)[int(len(ms_) * .95) - 1], 1),
                "off_topic_with_notes": sum(bool(retrieve.recall(st, ws, q).hits) for q in corpus.OFF_TOPIC), "off_topic": len(corpus.OFF_TOPIC)}
    return out


def paraphrases(root: Path) -> dict[str, Any]:
    """Questions in other words than the fact. Only the service's name is shared, and ten facts share that name."""
    from axon.agent.memory import MemoryLoader
    ws = root / "para"
    ws.mkdir()
    facts, _q = corpus.build(210)                              # every template for every service, once
    fill(ws, facts)
    ld = MemoryLoader(ws)
    ld.load_startup(include_managed=False)
    start = ld.render([x for x in ld.loaded if x.scope in ("auto", "global-memory", "repo-memory")])
    marks = {0: "listens on port", 1: " owns the ", 2: "stores its data in", 4: "is hosted in", 6: "Logs of the"}
    top1 = top8 = shown = 0
    for q, ref in corpus.PARAPHRASES:
        t, svc = ref.split("|")
        want = next(f for f in facts if marks[int(t)] in f and f" {svc} " in f)
        got: list[str] = []
        if has_store():
            from axon.memory import retrieve, store
            got = [h.fact["text"] for h in retrieve.recall(store.get(), ws, q).hits]
        top1 += got[:1] == [want]
        top8 += want in got
        shown += want in got or want in start
    return {"questions": len(corpus.PARAPHRASES), "answer_in_prompt": round(shown / len(corpus.PARAPHRASES), 3),
            "first": round(top1 / len(corpus.PARAPHRASES), 3), "recalled": round(top8 / len(corpus.PARAPHRASES), 3)}


def body(ws: Path) -> str:
    from axon.features import memory_files as mf
    return "\n".join(m.body for m in mf.list_memories(ws, ("project",)))


def statements_kept(root: Path) -> dict[str, Any]:
    """Typed statements -> notes: replaced, both kept, brought back after a deletion."""
    from axon.agent import auto_memory as am
    from axon.features import memory_hub as hub

    def fact(t: str) -> Any:
        return am.Fact(t, "facts")
    only_new = 0
    for i, pair in enumerate(corpus.CONTRADICTIONS):
        old, new = pair[0], pair[1]
        ws = root / f"c{i}"
        ws.mkdir()
        am.save_facts(ws, [fact(old)])
        am.save_facts(ws, [fact(new)])
        b = body(ws)
        only_new += new in b and old not in b
    reversed_ = 0
    for i, pair in enumerate(corpus.NEGATIONS):
        ws = root / f"n{i}"
        ws.mkdir()
        am.save_facts(ws, [fact(pair[0])])
        am.save_facts(ws, [fact(pair[1])])
        b = body(ws)
        reversed_ += pair[1] in b and pair[0] not in b
    both = 0
    for i, pair in enumerate(corpus.COMPATIBLE):
        ws = root / f"k{i}"
        ws.mkdir()
        am.save_facts(ws, [fact(pair[0])])
        am.save_facts(ws, [fact(pair[1])])
        b = body(ws)
        both += pair[0] in b and pair[1] in b
    back = 0
    sample = statements.DURABLE[:50]
    ws = root / "f"
    ws.mkdir()
    for t in sample:
        am.save_facts(ws, [fact(t)])
        hub.forget(ws, hub.forget_matches(ws, t))
        am.save_facts(ws, [fact(t)])
        back += t in body(ws)
    return {"contradictions": len(corpus.CONTRADICTIONS), "only_the_new_one_kept": only_new, "negations": len(corpus.NEGATIONS), "only_the_later_one_kept": reversed_, "compatible_pairs": len(corpus.COMPATIBLE), "both_kept": both,
            "deleted": len(sample), "learned_again": back}


def extraction() -> dict[str, Any]:
    from axon.agent.auto_memory import extract_facts
    out = {}
    for name, h in (("tuning", 0), ("held_out", 1)):
        tp, fp = sum(bool(extract_facts(s)) for s in statements.DURABLE[h::2]), sum(bool(extract_facts(s)) for s in statements.NOT_DURABLE[h::2])
        out[name] = {"recall": tp / 50, "false_saves": f"{fp}/50", "precision": round(tp / (tp + fp), 3)}
    return out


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
               "two_writers": two_writers(root), "paraphrases": paraphrases(root), "retrieval": [retrieval(root, n) for n in sizes]}
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
