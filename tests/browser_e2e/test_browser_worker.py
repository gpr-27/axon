"""The service worker runs the page commands: a turn that needs the page works with the side panel closed, a question
waits for a person, and a command that changed something is not run twice."""
from __future__ import annotations

import json
import time

from browser_harness import wait_for
from fakes import scripted


def _closed_panel(world, path="/"):
    tab = world.tab(path)
    panel = world.panel(tab)
    ref = world.refs(panel)
    panel.close()
    return tab, panel, ref


def test_commands_run_with_the_panel_closed(world):
    world.allow("full")
    tab, panel, ref = _closed_panel(world)
    assert "Show more" in world.read(panel)
    assert world.call("click", {"ref": ref("Show more")}, panel).done().ok
    wait_for(lambda: world.site.count("/clicked") == 1, 5, "the click")


def test_a_confirmation_with_no_panel_open_waits_and_is_never_given_by_itself(world):
    world.allow("full")
    tab, panel, ref = _closed_panel(world)
    call = world.call("click", {"ref": ref("Delete account")}, panel, timeout=3)
    time.sleep(5)                                         # longer than the action's own time: it waits for the person
    assert call.thread.is_alive() and world.site.count("/deleted") == 0
    panel = world.panel(tab)
    assert "Delete account" in panel.wait_card()
    panel.press("Deny")
    assert "denied" in call.done().err
    time.sleep(0.3)
    assert world.site.count("/deleted") == 0


def test_a_command_that_acted_is_not_run_again_when_it_is_sent_again(world):
    world.allow("full")
    tab, panel, ref = _closed_panel(world)
    params = {"ref": ref("Show more")}
    assert world.call("click", params, panel).done().ok
    done = wait_for(lambda: world.ext("readJournal().then((j) => Object.keys(j).find((k) => j[k].state === 'done'))"), 10, "the record")
    command = {"id": done, "action": "click", "params": params, "owner": panel.id}
    world.ext(f"receive({json.dumps(command)}).then(() => 1)")           # delivered a second time
    # what a restarted worker finds: started, never finished
    world.ext("writeJournal('cut-off', {state: 'started'}).then(() => 1)")
    world.ext(f"receive({json.dumps({**command, 'id': 'cut-off'})}).then(() => 1)")
    time.sleep(1)
    assert world.site.count("/clicked") == 1


def test_a_worker_killed_during_an_action_reports_unknown_and_does_not_repeat_it(world):
    world.site.pages["/slow"] = """<!doctype html><title>Slow</title><button type=button
onclick="fetch('/pressed'); const t = Date.now(); while (Date.now() - t < 4000);">Once</button>"""
    world.allow("full")
    panel = world.panel(world.tab("/slow"))
    ref = world.refs(panel)("Once")
    panel.close()
    call = world.call("click", {"ref": ref}, panel, timeout=60)
    wait_for(lambda: world.site.count("/pressed") == 1, 20, "the click")
    worker = next(t for t in world.chrome.targets() if t["type"] == "service_worker" and "occlig" in t["url"])
    world.chrome.cdp("Target.closeTarget", {"targetId": worker["targetId"]})
    time.sleep(0.5)
    world.tab("/")                                        # any tab event wakes it
    world.sw = world._worker()
    assert "Unknown result" in call.done(30).err
    time.sleep(2)
    assert world.site.count("/pressed") == 1


def test_axon_asks_about_a_delete_once_and_names_it(world):
    world.allow("full")
    panel = world.panel(world.tab("/"))
    ref = world.refs(panel)("Delete account")
    world.model._turns = scripted(("BrowserRead", {}), ("BrowserClick", {"ref": ref}), "done")
    panel.send("delete my account")
    card = panel.wait_card()
    assert "BrowserClick" in card and "Delete account" in card and world.site.count("/deleted") == 0
    panel.press("Allow")
    wait_for(lambda: len(world.model.requests) == 3, 20, "the answer")   # no second card holds the click up
    assert world.site.count("/deleted") == 1
