"""A page that is reloaded, or whose server is restarted, shows every word and every step exactly once."""
import sys

import pytest

if sys.platform == "win32":
    pytest.skip("needs POSIX signals and terminals", allow_module_level=True)

import json
import signal

from app import BOX, Gate, answers, idle, new_chat, rules, send

PARTS = ["Alpha one. ", "Bravo two. ", "Charlie three. ", "Delta four."]
FEED = "document.querySelector('.pane.on .feed')"


def _slow(gates):
    """An answer in four parts that waits at each gate, after a tool call."""
    def fn(req):
        if any(m.get("role") == "tool" for m in req.messages[-1:]):
            return [x for i, part in enumerate(PARTS) for x in ([{"text": part}] + ([{"delay": gates[i]}] if i < len(gates) else []))]
        return [{"tool": "Read", "args": {"file_path": "app.py"}}]
    return fn


def _once(p):
    said = p.text(".pane.on .feed")
    return {part.strip(): said.count(part.strip()) for part in PARTS}


def test_reloading_in_the_middle_of_an_answer_loses_and_repeats_nothing(app, browser):
    gates = [Gate(), Gate(), Gate()]
    app.script(_slow(gates))
    try:
        sid, p = new_chat(app, browser)
        send(p, "Say the parts")
        for i, g in enumerate(gates):
            assert g.reached.wait(60), p.text(".pane.on .feed")
            p.wait(f"{FEED}.innerText.includes({json.dumps(PARTS[i].strip())})", what=f"part {i}")
            p.js(f"{BOX}.value = 'draft {i}'")
            p.reload()
            p.wait(f"!!{BOX} && {FEED}.innerText.includes({json.dumps(PARTS[i].strip())})", what=f"part {i} after the reload")
            p.pause(0.4)
            assert _once(p) == {x.strip(): int(k <= i) for k, x in enumerate(PARTS)}
            assert p.count(".pane.on .feed .entry.u") == 1 and p.count(".pane.on .feed .tool") == 1
            g.open()
        p.wait(f"{FEED}.innerText.includes('Delta four.')")
        idle(app, sid)
        p.wait("!document.querySelector('.pane.on .turnbar .spin')")
        assert _once(p) == {x.strip(): 1 for x in PARTS} and len(answers(p)) == 1
        assert p.count(".pane.on .feed .entry.u") == 1 and p.count(".pane.on .feed .tool") == 1
        p.close()
    finally:
        [g.open() for g in gates]


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGKILL], ids=["restart", "crash"])
def test_a_restart_under_an_open_page_loses_and_repeats_nothing(app, browser, sig):
    app.script(rules)
    sid, p = new_chat(app, browser)
    send(p, "hello one")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    idle(app, sid)
    gate = Gate()
    app.script(_slow([gate]))
    try:
        send(p, "Say the parts")
        assert gate.reached.wait(60)
        p.wait(f"{FEED}.innerText.includes('Alpha one.')")
        p.js(f"{BOX}.value = 'my draft'")
        app.stop(sig)
        app.start()
        app.script(rules)
        p.wait("!document.querySelector('.pane.on .turnbar .spin')", timeout=60, what="the broken turn to end")
        p.wait(f"{FEED}.querySelectorAll('.entry.u').length === 2")
        assert p.js(f"{BOX}.value") == "my draft"
        said = p.text(".pane.on .feed")
        assert said.count("OK, noted.") == 1 and said.count("hello one") == 1
        if sig == signal.SIGINT:
            assert said.count("Alpha one.") == 1
        p.js(f"{BOX}.value = ''")
        send(p, "hello two")                                # the same page goes on with the new server
        p.wait(f"{FEED}.innerText.split('OK, noted.').length === 3", timeout=60, what="the next answer")
        idle(app, sid)
        p.pause(0.6)
        assert p.text(".pane.on .feed").count("hello two") == 1 and p.count(".pane.on .feed .entry.u") == 3
        p.close()
    finally:
        gate.open()


def test_a_long_chat_opens_at_its_end_and_pages_back(app, browser):
    app.script(rules)
    sid = app.api("/api/chat/send", {"text": "hello", "session": app.api("/api/chat/new", {})["session"]})["session"]
    idle(app, sid)
    folder = next(d for d in app.env.axon_home.rglob(sid) if d.is_dir())
    with open(folder / "web-events.jsonl", "w", encoding="utf-8") as f:
        n = 0
        for turn in range(1, 4001):
            for kind, data in (("user", {"text": f"question {turn}", "chars": 10}), ("turn_start", {}), ("text_delta", {"text": f"answer {turn}."}),
                               ("turn_end", {"stop_reason": "end_turn"}), ("idle", {"queue": 0})):
                n += 1
                f.write(json.dumps({"seq": n, "ts": 1.7e9 + n, "type": kind, "parent": "", "data": data}) + "\n")
    q = app.page(browser, f"/#/chat/{sid}")
    q.wait(f"{FEED}.innerText.includes('answer 4000.')", timeout=60)
    first = q.js(f"{FEED}.querySelector('.entry.u .md').innerText.trim()")
    assert first != "question 1"
    q.click("button.earlier")
    q.wait(f"{FEED}.querySelector('.entry.u .md').innerText.trim() !== {json.dumps(first)}", timeout=60, what="earlier messages")
    nums = q.js(f"[...{FEED}.querySelectorAll('.entry.u .md')].map(e => Number(e.innerText.trim().split(' ')[1]))")
    assert nums == list(range(nums[0], 4001))
    q.close()
