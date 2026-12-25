import threading

from axon.features import browser_bridge as bb


def test_the_background_bridge_ends_for_new_code_but_never_in_a_turn(monkeypatch):
    stamps = iter([(1, 1.0), (1, 2.0)])
    monkeypatch.setattr(bb, "_code_stamp", lambda: next(stamps, (1, 3.0)))
    busy = iter([True, True])

    class Server:
        stopping = False
        ended = 0

        def working(self):
            return next(busy, False)

        def shutdown(self):
            self.ended += 1
    server, changed = Server(), threading.Event()
    bb._end_when_code_changes(server, changed, every=0)
    assert server.ended == 1 and changed.is_set() and next(busy, None) is None      # it waited for both busy looks
