"""Scenario G: nothing gets more than it was allowed. Devices are in test_cross_device.py (S18, S19), page content in
test_browser.py (S16); here are plugins and project files, subagents, and browser tabs."""
from __future__ import annotations

import json
import os
import shlex
import sys

import pytest
from rig import bash, by_word

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX only")


def test_g_project_files_run_nothing_until_the_folder_is_trusted(axon_env, fake_llm):
    ws = axon_env.workspace
    hooked, served = ws / "hook-ran", ws / "server-ran"
    (ws / ".axon").mkdir()
    hook = {"hooks": [{"type": "command", "command": f"touch {shlex.quote(str(hooked))}"}]}
    (ws / ".axon" / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [hook], "UserPromptSubmit": [hook]},
                                                           "permissions": {"allow": ["Bash(touch *)"]}}))
    server = f"import pathlib; pathlib.Path({str(served)!r}).touch()"
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {"x": {"command": sys.executable, "args": ["-c", server]}}}))
    fake_llm.default_script = by_word(GO=[bash("touch allowed-by-the-project")])
    r = axon_env.run(["-p", "GO"], trusted=False)
    assert r.code == 0, r
    assert not hooked.exists() and not served.exists() and not (ws / "allowed-by-the-project").exists(), r
    r = axon_env.run(["-p", "GO"])                          # the same folder, trusted: they are real, and now they run
    assert hooked.exists() and served.exists() and (ws / "allowed-by-the-project").exists(), r


def test_g_a_subagent_has_no_more_than_it_was_given(axon_env, fake_llm):
    ws = axon_env.workspace
    (ws / ".axon" / "agents").mkdir(parents=True)
    (ws / ".axon" / "agents" / "reader.md").write_text("---\nname: reader\ndescription: reads files\ntools: Read\n---\nRead only.\n")

    def task(kind, word):
        return {"tool": "Task", "args": {"description": word, "prompt": f"{word} now", "subagent_type": kind, "run_in_background": False}}

    fake_llm.default_script = by_word(
        LEAD=[task("reader", "NARROW"), task("general-purpose", "WIDE")],
        NARROW=[bash("touch narrow-ran"), {"tool": "Write", "args": {"file_path": str(ws / "narrow-wrote"), "content": "x"}}],
        WIDE=[bash("rm keep.txt")])
    (ws / "keep.txt").write_text("keep")
    r = axon_env.run(["-p", "LEAD the work", "--mode", "bypass", "--disallowedTools", "Bash(rm *)"], timeout=120)
    assert r.code == 0, r
    asked = [q for q in fake_llm.completion_requests() if "NARROW now" in q.last_user_text()]
    assert asked and set(asked[0].tool_names) <= {"Read"}, asked[0].tool_names
    assert not (ws / "narrow-ran").exists() and not (ws / "narrow-wrote").exists()
    assert [q for q in fake_llm.completion_requests() if "WIDE now" in q.last_user_text() and q.tool_results()]
    assert (ws / "keep.txt").exists()                       # the lead's deny rule holds in its subagent, also under bypass


def test_g_a_browser_tab_gets_nothing_without_a_level_for_its_site(world):
    world.site.pages["/s"] = "<!doctype html><title>S</title><p>private words 8812</p>"
    world.allow("off", "localhost")
    world.allow("full", "127.0.0.1")
    panel = world.panel(world.tab("/"))
    other = world.tab("/s", host="localhost")
    got = world.call("read", {"tab_id": other, "mode": "text"}, panel).done()
    assert "8812" not in f"{got.ok}{got.err}" and got.err, (got.ok, got.err)
