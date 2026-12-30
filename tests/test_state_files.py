"""Axon's own bookkeeping lives in state/: the move from the home folder, and the same protection in both places."""
import os
import stat
from pathlib import Path

import pytest

from axon import storage
from axon.permissions import paths


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "axhome"
    h.mkdir()
    monkeypatch.setenv("AXON_HOME", str(h))
    return h


def _old_layout(home: Path) -> dict[str, str]:
    """Every moved name in its old place, with its own content."""
    out = {}
    for name in storage.MOVED_TO_STATE:
        p = home / name
        if name in ("browser_workspace", "browser_shots", "browser_chats", "browser_recipes", "migrations"):
            p.mkdir()
            p = p / "a.txt"
        p.write_text(f"was {name}")
        p.chmod(0o600)
        out[name] = str(p.relative_to(home))
    return out


def test_one_start_moves_everything_with_its_content_and_mode(home):
    old = _old_layout(home)
    (home / "phone-devices.json.lock").touch()
    storage.ensure_home_layout()
    for name, inside in old.items():
        assert (home / "state" / inside).read_text() == f"was {name}", name
        assert not os.path.lexists(home / name), name
        if os.name != "nt":
            assert stat.S_IMODE((home / "state" / inside).stat().st_mode) == 0o600
    if os.name != "nt":
        assert not (home / "phone-devices.json.lock").exists()
        assert stat.S_IMODE((home / "state").stat().st_mode) == 0o700
    assert [r for r in storage.storage_tree()["entries"] if r["status"] == "unknown"] == []


def test_the_new_place_wins_and_the_old_one_is_left_alone(home):
    (home / "state").mkdir()
    (home / "browser_token").write_text("old")
    (home / "state" / "browser_token").write_text("new")
    assert storage.state_path("browser_token").read_text() == "new"
    assert (home / "browser_token").read_text() == "old"


@pytest.mark.parametrize("name", ["dashboard-secret.json", "phone-devices.json"])
def test_a_revoke_by_an_older_axon_that_still_runs_counts(home, name):
    (home / name).write_text("before")
    new = storage.state_path(name)
    (home / name).write_text("revoked")                        # the older version wrote its place again
    os.utime(new, (1, 1))
    assert storage.state_path(name).read_text() == "revoked" and not (home / name).exists()


def test_a_move_that_fails_keeps_the_old_path(home, monkeypatch):
    (home / "trusted-folders.json").write_text("{}")
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError()))
    assert storage.state_path("trusted-folders.json") == home / "trusted-folders.json"


def test_two_processes_moving_at_once_both_find_the_file(home, monkeypatch):
    (home / "browser_token").write_text("t")
    real = os.replace

    def someone_else_first(a, b):
        real(a, b)
        real(a, b)          # the file is gone: what the slower one sees

    monkeypatch.setattr(os, "replace", someone_else_first)
    assert storage.state_path("browser_token").read_text() == "t"


@pytest.mark.skipif(os.name == "nt", reason="links")
def test_links_are_not_moved_or_followed(home, tmp_path):
    (tmp_path / "dotfiles.json").write_text("{}")
    (home / "trusted-folders.json").symlink_to("../dotfiles.json")
    assert storage.state_path("trusted-folders.json") == home / "trusted-folders.json"
    (tmp_path / "elsewhere").mkdir()
    (home / "state").symlink_to(tmp_path / "elsewhere")
    (home / "browser_token").write_text("t")
    assert storage.state_path("browser_token") == home / "browser_token"
    assert not list((tmp_path / "elsewhere").iterdir())


def test_a_home_that_is_your_home_folder_is_not_rearranged(home, monkeypatch):
    monkeypatch.setattr(storage, "_is_home_or_above", lambda p: True)
    (home / "migrations").mkdir()
    assert storage.state_path("migrations") == home / "migrations"


def test_trust_the_dashboard_the_phones_and_the_token_survive_the_move(home, tmp_path):
    from axon.features import browser_bridge, dash_devices, dashboard
    from axon.hooks import trust
    ws = tmp_path / "ws"
    ws.mkdir()
    trust._save_store({str(ws.resolve()): {"sha256": "x"}})
    token = browser_bridge.saved_token()
    key = dashboard.SignIns().key()
    for name in ("trusted-folders.json", "browser_token", "dashboard-secret.json"):      # as an older version left them
        os.replace(home / "state" / name, home / name)
    storage.ensure_home_layout()
    assert str(ws.resolve()) in trust.load_store()
    assert browser_bridge.saved_token() == token and dashboard.SignIns().key() == key
    assert dash_devices.DeviceStore(dashboard.SignIns()).path == home / "state" / "phone-devices.json"


SECRETS = ("browser_token", "dashboard-secret.json", "browser_profile.json", "phone-devices.json", "phone-tls.pem")


@pytest.mark.parametrize("name", SECRETS)
@pytest.mark.parametrize("folder", ["", "state"])
def test_both_places_are_secret_with_their_copies(home, name, folder):
    rel = f"{folder}/{name}".lstrip("/")
    assert storage.secret_home_kind(rel) == "always"
    assert storage.secret_home_kind(rel + ".12.ab.tmp") == "always"
    import re
    assert any(re.fullmatch(rx, rel) for rx in storage.secret_home_regexes())
    (home / "state").mkdir(exist_ok=True)
    (home / rel).write_text("s3cret")
    assert home / rel in paths.axon_secret_files(home)
    assert paths.is_protected_path(home / rel)


@pytest.mark.parametrize("folder", ["", "state"])
def test_temporary_names_are_secret_in_both_places(home, folder):
    import re
    for name in (".dash-secret.ab", "browser_profile.tmp"):
        rel = f"{folder}/{name}".lstrip("/")
        assert storage.secret_home_kind(rel) == "always"
        assert any(re.fullmatch(rx, rel) for rx in storage.secret_home_regexes())


def test_browser_chats_stay_reopenable_when_their_workspace_moves(home):
    from axon.features import browser_bridge
    from axon.session.store import SessionStore
    old = home / "browser_workspace"
    old.mkdir()
    store = SessionStore(old)
    sid = store.open()
    store.append_user("fill the form")
    store.release()
    storage.ensure_home_layout()
    browser_bridge.panel_defaults()
    assert SessionStore(home / "state" / "browser_workspace").exists(sid)
