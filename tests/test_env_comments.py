"""~/.axon/.env as a person reads it: a header in a new file, whose key each added line is, nothing else touched."""
from __future__ import annotations

import os

import pytest

from axon import storage
from axon.providers import keystore as ks
from axon.providers.catalog import save_api_key


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(var, "")
    return tmp_path


def test_a_new_file_says_what_it_is_and_whose_key_each_line_is(home):
    path = ks.user_env_path()
    ks.set_env_value(path, "OPENAI_API_KEY", "sk-one-000000000000")
    save_api_key("ANTHROPIC_API_KEY", "sk-ant-000000000000")
    assert path.read_text() == (ks.ENV_HEADER + '# OpenAI (added by Axon)\nOPENAI_API_KEY="sk-one-000000000000"\n'
                                '# Anthropic (added by Axon)\nANTHROPIC_API_KEY="sk-ant-000000000000"\n')
    assert path.stat().st_mode & 0o777 == 0o600 or os.name == "nt"
    ks.set_env_value(path, "OPENAI_API_KEY", "sk-two-000000000000")       # replaced: one comment still
    assert path.read_text().count("# OpenAI") == 1 and "sk-two" in path.read_text()
    assert ks.remove_env_value(path, "OPENAI_API_KEY")
    assert "OpenAI" not in path.read_text() and path.read_text().startswith(ks.ENV_HEADER)


def test_a_persons_own_lines_stay_as_they_are(home):
    path = ks.user_env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    mine = "# my notes\n# OpenAI work account\nexport OPENAI_API_KEY=old\n\nOTHER='a b'\n"
    path.write_bytes(mine.encode())
    ks.set_env_value(path, "OPENAI_API_KEY", "new-000000000000")
    assert path.read_text() == mine.replace("=old", '="new-000000000000"')       # no header, no comment added
    ks.set_env_value(path, "MY_TOKEN", "t-000000000000")                         # no provider: no comment
    assert path.read_text().endswith('OTHER=\'a b\'\nMY_TOKEN="t-000000000000"\n')
    ks.remove_env_value(path, "OPENAI_API_KEY")
    assert "# OpenAI work account\n\n" in path.read_text()


def test_a_projects_env_gets_no_comments(home):
    path = home / "proj" / ".env"
    ks.set_env_value(path, "OPENAI_API_KEY", "sk-one-000000000000")
    assert path.read_text() == 'OPENAI_API_KEY="sk-one-000000000000"\n'


def test_a_file_that_cannot_be_read_is_not_written_over(home):
    path = ks.user_env_path()
    path.mkdir(parents=True)                     # reading it fails with something other than "not there"
    with pytest.raises(OSError):
        ks.set_env_value(path, "OPENAI_API_KEY", "sk-one-000000000000")


def test_the_temporary_copies_of_the_key_file_stay_secret():
    for name in (".env", "..env.a1b2c3.tmp"):
        assert storage.secret_home_kind(name) == "always"
