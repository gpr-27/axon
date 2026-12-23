"""The in-memory page behind the full-screen mode (axon.ui.vscreen)."""
import os
import threading
import time

from axon.ui.fullscreen import Screen
from axon.ui.vscreen import Page, plain


def page(cols: int = 20, rows: int = 10) -> Page:
    return Page(cols, rows, lambda: None, lambda: False, lambda seq: None)


def texts(p: Page) -> list[str]:
    return [plain(ln.text()).rstrip() for ln in p.lines]


def feed(p: Page, *parts: str) -> Page:
    for part in parts:
        p.write(part)
    return p


def test_plain_rows_and_carriage_return_overwrite() -> None:
    assert texts(feed(page(), "one\ntwo\rTW\n"))[:2] == ["one", "TWo"]


def test_an_escape_sequence_may_arrive_in_pieces() -> None:
    p = feed(page(), "a\x1b[3", "1mred\x1b", "[0m\n")
    assert texts(p)[0] == "ared"
    assert "\x1b[" in p.lines[0].text()


def test_cursor_up_and_erase_replace_printed_rows() -> None:
    assert [t for t in texts(feed(page(), "a\nb\nc\n", "\x1b[2A\x1b[J", "x\n")) if t] == ["a", "x"]


def test_a_long_row_wraps_and_joins_again_after_a_resize() -> None:
    p = feed(page(10), "abcdefghijklmno\n")
    assert texts(p)[:2] == ["abcdefghij", "klmno"]
    p.resize(30, 10)
    assert texts(p)[0] == "abcdefghijklmno"


def test_a_rail_is_repeated_in_front_of_wrapped_rows_and_not_kept_twice() -> None:
    p = feed(page(40), "│ alpha beta gamma delta epsilon\n")
    p.resize(20, 10)
    rows = [t for t in texts(p) if t]
    assert len(rows) > 1 and all(r.startswith("│ ") and len(r) <= 20 for r in rows)
    p.resize(12, 10)
    p.resize(40, 10)
    assert texts(p)[0] == "│ alpha beta gamma delta epsilon"


def test_keys_read_by_two_threads_keep_their_order() -> None:
    """The pump takes a key while a reader is already waiting for the lock: the reader must get that key first."""
    null = os.open(os.devnull, os.O_WRONLY)
    screen = Screen(fd=null)
    typed, pump_reads = ["g", "o"], threading.Event()

    def terminal(_timeout: float, _resize: bool) -> str | None:
        if threading.current_thread().name == "pump" and not pump_reads.is_set():
            pump_reads.set()
            while not screen._readers:
                time.sleep(0.001)
            time.sleep(0.1)                       # the reader has found nothing kept and now waits for the lock
        return typed.pop(0) if typed else None

    screen._real_read, screen._on = terminal, True
    pump = threading.Thread(target=screen._pump_loop, name="pump", daemon=True)
    pump.start()
    try:
        assert pump_reads.wait(5)
        assert [screen.read_key(2), screen.read_key(2)] == ["g", "o"]
    finally:
        screen._stop.set()
        pump.join(5)
        os.close(null)


def test_a_window_title_written_while_a_frame_is_drawn_does_not_freeze_the_screen() -> None:
    """The writer holds the page and wants the terminal; the painter must not hold the terminal and want the page."""
    null = os.open(os.devnull, os.O_WRONLY)
    screen = Screen(fd=null)
    screen._on = True
    drawing, titled = threading.Event(), threading.Event()
    compose, control = screen.compose, screen.page._control

    def slow_compose():
        drawing.set()
        titled.wait(5)                            # the writer is inside write() now
        return compose()

    def title(seq: str) -> None:
        titled.set()
        time.sleep(0.05)
        control(seq)

    screen.compose, screen.page._control = slow_compose, title
    painter = threading.Thread(target=screen.paint, daemon=True)
    writer = threading.Thread(target=lambda: (drawing.wait(5), screen.write("\x1b]0;axon\x07")), daemon=True)
    painter.start()
    writer.start()
    painter.join(5)
    writer.join(5)
    assert titled.is_set() and not painter.is_alive() and not writer.is_alive()
    os.close(null)


def test_printed_text_cannot_reach_the_clipboard_or_the_terminal_settings() -> None:
    sent: list[str] = []
    page = Page(80, 24, lambda: None, lambda: False, sent.append)
    for seq in ("\x1b]52;c;aGk=\x07", "\x1b]52;c;aGk=\x1b\\", "\x1b]10;?\x07", "\x1b]1337;File=x:AA\x07", "\x1b]0;axon\x07", "\x1b]9;done\x07"):
        for tok in page.tokens(seq):
            page.feed(tok)
    assert sent == ["\x1b]0;axon\x07", "\x1b]9;done\x07"]
