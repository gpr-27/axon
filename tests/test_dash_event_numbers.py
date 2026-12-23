"""One sequence and one epoch for a chat's live events and its saved record: a page resumes by number, never by clock."""
import json
import threading
import time

import pytest

from axon.features.dash_runtime import EventHub, EventLog, Runtime


class Session:
    def __init__(self, folder, sid="s1"):
        self.folder, self.active_session_id = folder, sid

    def _file(self, sid):
        return self.folder / sid / "session.jsonl"


class Agent:
    busy = False
    message_queue = None

    def __init__(self, folder):
        self.session = Session(folder)


@pytest.fixture
def make(tmp_path):
    return lambda: Runtime("", Agent(tmp_path), tmp_path)


def _text(recs):
    return "".join(r["data"]["text"] for r in recs if r["type"] == "text_delta")


def test_the_record_and_the_stream_share_their_numbers(make):
    rt = make()
    rt.hub.emit("user", {"text": "hi"})
    for ch in "abc":
        rt.hub.emit("text_delta", {"text": ch})
    rt.hub.emit("tool_write", {"id": "x"})              # live only: it takes a number and leaves no record
    rt.record("shell_command", {"command": "ls"})       # recorded only: it takes a number and is not sent
    rt.hub.emit("idle", {})
    snap = rt.snapshot()
    assert [(r["type"], r["seq"]) for r in snap["events"]] == [("user", 1), ("text_delta", 4), ("shell_command", 6), ("idle", 7)]
    assert snap["seq"] == rt.hub.seq == 7 and snap["epoch"] == rt.hub.epoch
    assert [n for n, _ in rt.hub.read(4, timeout=0)[0]] == [5, 7]


def test_a_snapshot_in_the_middle_of_an_answer_joins_the_stream_exactly(make):
    rt = make()
    words, stop = [f"w{i} " for i in range(3000)], threading.Event()

    def talk():
        for w in words:
            rt.hub.emit("text_delta", {"text": w})
        stop.set()
    t = threading.Thread(target=talk)
    t.start()
    tries = 0
    while not stop.is_set() or not tries:
        snap = rt.snapshot(limit=10_000)
        head = _text(snap["events"])
        cut, live, since = rt.hub.seq, "", snap["seq"]
        while since < cut:
            events, gap = rt.hub.read(since, timeout=1)
            assert not gap
            for n, d in events:
                since, live = n, live + d["text"]
        assert ("".join(words)).startswith(head + live)
        tries += 1
        time.sleep(0.001)
    t.join()
    assert _text(rt.snapshot(limit=10_000)["events"]) == "".join(words)


def test_a_new_process_goes_on_from_the_record_with_a_new_epoch(make):
    a = make()
    for i in range(5):
        a.hub.emit("note", {"message": str(i)})
    a.event_log().flush()
    b = make()
    assert b.snapshot()["seq"] == 5 and b.hub.epoch != a.hub.epoch
    assert b.hub.emit("note", {"message": "next"}) == 6
    events, gap = b.hub.read(5, timeout=0)
    assert [n for n, _ in events] == [6] and not gap
    assert b.hub.read(3, timeout=0)[1]                  # 4 and 5 are only in the record: the reader is told


def test_the_last_number_is_found_behind_a_very_long_line(tmp_path):
    log = EventLog(tmp_path)
    log.append("note", {"message": "a"})
    log.append("tool_result", {"changes": ["x" * 200_000]})
    assert EventLog(tmp_path).seq == 2


def test_a_reader_is_told_exactly_when_it_missed_something():
    hub = EventHub(cap=5)
    for i in range(20):
        hub.emit("x", {"i": i})
    assert hub.read(14, timeout=0)[1] and not hub.read(15, timeout=0)[1]
    assert hub.read(20, timeout=0) == ([], False)


def _write(folder, n, rewound=()):
    """n events: a user message every 10; *rewound* are (after, cut) pairs."""
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "web-events.jsonl", "w", encoding="utf-8") as f:
        for i in range(1, n + 1):
            cut = dict(rewound).get(i)
            rec = {"seq": i, "ts": float(i), "type": "rewound" if cut else "user" if i % 10 == 1 else "note", "parent": "",
                   "data": {"cut_seq": cut} if cut else {"message": f"m{i}"}}
            f.write(json.dumps(rec) + "\n")


def test_a_long_record_comes_newest_first_and_pages_back_to_the_start(tmp_path):
    _write(tmp_path, 30_000)
    log = EventLog(tmp_path)
    t0 = time.monotonic()
    page = log.page()
    took = time.monotonic() - t0
    assert page["events"][-1]["seq"] == 30_000 and page["has_before"] and took < 5
    assert page["events"][0]["type"] == "user" and page["first_ts"] == 1.0
    seen = [r["seq"] for r in page["events"]]
    while page["has_before"]:
        page = log.page(before=page["events"][0]["seq"])
        seen = [r["seq"] for r in page["events"]] + seen
    assert seen == list(range(1, 30_001))


def test_turns_removed_by_a_rewind_stay_out_of_older_pages(tmp_path):
    _write(tmp_path, 100, rewound=[(95, 31)])           # 31 to 94 were taken back
    log = EventLog(tmp_path)
    page = log.page(limit=5)
    seen = [r["seq"] for r in page["events"]]
    while page["has_before"]:
        page = log.page(before=page["events"][0]["seq"], limit=5)
        seen = [r["seq"] for r in page["events"]] + seen
    assert seen == [*range(1, 31), *range(95, 101)]


def test_a_page_has_a_size_limit_too(tmp_path):
    log = EventLog(tmp_path)
    for i in range(40):
        log.append("user", {"text": "u"})
        log.append("note", {"message": "x" * 100_000})
    page = log.page(max_bytes=1_000_000)
    assert 10 <= len(page["events"]) <= 24 and page["has_before"] and page["events"][0]["type"] == "user"


def test_a_long_answer_reaches_the_disk_while_it_streams(make):
    rt = make()
    for i in range(6):
        rt.hub.emit("text_delta", {"text": f"{i} ", "ts": 100.0 + i})
    on_disk = [json.loads(x) for x in rt.event_log().path.read_text("utf-8").splitlines()]
    assert _text(on_disk).startswith("0 1 2 ")          # a crash loses at most the last few seconds
