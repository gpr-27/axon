"""Saved outputs are found by name: number, tool, what it was. Never a secret, safe everywhere, short."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from axon import storage


def test_outputs_are_numbered_and_named_after_what_ran(workspace: Path) -> None:
    first = storage.save_full_output(workspace, "s1", "bash pytest -q tests/e2e/test_e2e_d_repl.py", "one")
    second = storage.save_full_output(workspace, "s1", "Read /a/b/CON.txt", "two")
    assert first is not None and second is not None
    assert first.name == "001-bash-pytest-test_e2e_d_repl.py.txt" and second.name == "002-read-con.txt"
    assert first.read_text(encoding="utf-8") == "one"


@pytest.mark.parametrize("secret", ["sk-abcdefghijklmnopqrstuvwx", "hunter2secretpass"])
@pytest.mark.parametrize("command", ["export API_KEY={}; env", "curl -H 'Authorization: Bearer {}' https://x.example/a",
                                     "mysql -p {} db", "curl https://bob:{}@x.example/q?k={}", "echo {}"])
def test_no_secret_in_a_name(workspace: Path, secret: str, command: str) -> None:
    path = storage.save_full_output(workspace, "s2", "bash " + command.format(secret, secret), "x")
    assert path is not None and secret[:8] not in path.name and secret[-8:] not in path.name


def test_names_are_short_and_safe_on_windows(workspace: Path) -> None:
    path = storage.save_full_output(workspace, "s3", 'bash <>:"/\\|?* ' + "word " * 80, "x")
    assert path is not None and len(path.name) <= 60 and re.fullmatch(r"\d{3}-[a-z0-9_.\-]+\.txt", path.name)


def test_a_shell_log_keeps_an_earlier_one(tmp_path: Path) -> None:
    first = storage.shell_log_path(tmp_path, "bash_2")
    assert first.name == "shell-bash_2.log"
    first.write_text("old", encoding="utf-8")
    assert storage.shell_log_path(tmp_path, "bash_2").name == "shell-bash_2-2.log"
