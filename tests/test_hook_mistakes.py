"""A mistake in the hooks settings is said, not silently skipped."""
from axon.hooks.manager import HookManager


def test_mistakes_are_listed_and_a_matcher_list_means_either(tmp_path):
    m = HookManager(None, tmp_path)
    out = []
    m.load_errors = []
    m._add_from({"PreToolUze": [{"hooks": [{"command": "true"}]}], "Stop": {"command": "true"},
                 "PreToolUse": [{"matcher": ["Edit", "Write"], "hooks": [{"command": "true"}, {"type": "comand", "command": "x"}]}]},
                "settings.json", out)
    errors = " / ".join(m.load_errors)
    assert "'PreToolUze' is not a hook event" in errors and "Stop hooks must be a list" in errors and "'comand'" in errors
    hook = next(h for h in out if h.event == "PreToolUse")
    assert hook.matches("Write") and hook.matches("Edit") and not hook.matches("Read")
