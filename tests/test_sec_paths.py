"""SEC-6 and SEC-5: no tool, @-mention or shell command reads Axon's own keys, under any spelling of the path."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon import storage
from axon.config import Settings
from axon.errors import PermissionDenied
from axon.permissions import paths, sandbox
from axon.permissions.engine import PermissionEngine, shell_credential_access
from axon.tools import create_default_registry
from axon.tools import search

FAKE = "madeup-value-0123456789"
ALWAYS = [*storage.SECRET_HOME_FILES, *(f"{d}/20260101-000000/.env" for d in storage.SECRET_HOME_DIRS)]
COPIES = [".env.x1y2", "..env.ab.tmp", ".vault.json.ab.tmp", "mcp-auth.json.tmp", ".dash-secret.ab", "browser_token.12.ab.tmp",
          "browser_profile.tmp", "plugins/.secrets.json.ab.tmp",
          "state/browser_token.12.ab.tmp", "state/.dash-secret.ab", "state/browser_profile.tmp", "state/.phone-tls.pem.ab",
          "state/.phone-devices.json.ab"]
KEYED = {
    "settings.json": json.dumps({"env": {"OPENAI_API_KEY": FAKE}}),
    "config.toml": f'model = "x"\napi_key = "{FAKE}"\n',
    "mcp.json": json.dumps({"mcpServers": {"a": {"url": "https://x.test", "headers": {"Authorization": f"Bearer {FAKE}"}}}}),
}
ORDINARY = ["skills/a/SKILL.md", "memory/MEMORY.md", "projects/p/sessions/s/outputs/o.txt", "projects/p/plans/plan.md", "AXON.md",
            "keybindings.json", "projects/p/memory/token.md"]


@pytest.fixture(params=[".axon", "custom"])
def home(request, tmp_path, monkeypatch) -> Path:
    h = tmp_path / "home"
    axon = h / ".axon" if request.param == ".axon" else tmp_path / "elsewhere" / "ax"
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))
    monkeypatch.setenv("AXON_HOME", str(axon))
    for rel in [*ALWAYS, *COPIES, *ORDINARY]:
        put(axon / rel, f"KEY={FAKE}\n")
    for rel, text in KEYED.items():
        put(axon / rel, text)
    return axon


@pytest.fixture
def ws(tmp_path) -> Path:
    w = tmp_path / "ws"
    w.mkdir()
    return w


def put(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def outcome(ws: Path, name: str, args: dict, mode: str = "bypass") -> str:
    return PermissionEngine(Settings(workspace=ws, mode=mode)).check(create_default_registry().get(name), args).outcome


def tool_ctx(ws: Path) -> SimpleNamespace:
    return SimpleNamespace(workspace=ws, settings=Settings(workspace=ws), cancel_event=None)


def test_the_list_covers_every_file_axon_writes_a_secret_to(home):
    from axon.commands import plugins
    from axon.features import browser_bridge, vault
    from axon.mcp import oauth
    from axon.providers.catalog import axon_env_file
    writers = [browser_bridge.token_file(), browser_bridge.profile_path(), vault.PlainFileBackend()._path(), vault.EncryptedFileBackend()._path(),
               vault.backup_root() / "x" / "mcp-auth.json", oauth.auth_store_path(), plugins._secrets_file(), axon_env_file(),
               storage.axon_home() / "dashboard-secret.json"]
    for p in writers:
        assert paths.credential_location(p), p


@pytest.mark.parametrize("rel", [*ALWAYS, *COPIES, *KEYED])
def test_every_tool_is_refused_in_bypass_mode(home, ws, rel):
    target = str(home / rel)
    for name, args in (("Read", {"file_path": target}), ("Write", {"file_path": target, "content": "x"}),
                       ("Edit", {"file_path": target, "old_string": "a", "new_string": "b"}), ("Grep", {"pattern": "x", "path": target}),
                       ("Glob", {"pattern": target}), ("NotebookEdit", {"notebook_path": target, "new_source": "x"}),
                       ("Patch", {"patch": f"--- {target}\n+++ {target}\n@@ -1 +1 @@\n-a\n+b\n"}),
                       ("Bash", {"command": f"cat '{target}'"}), ("Bash", {"command": f"cd '{home}' && cat {rel}"})):
        assert outcome(ws, name, args) == "deny", (name, args)
    with pytest.raises(PermissionDenied):
        paths.resolve_in_workspace(ws, target)
    assert paths.is_protected_path(target)          # what @-mentions, dropped files and AXON.md imports ask


def test_a_secret_that_does_not_exist_yet_is_refused_too(home, ws):
    for rel in ("browser_token", "state/browser_token"):
        (home / rel).unlink()
        assert outcome(ws, "Write", {"file_path": str(home / rel), "content": "x"}) == "deny"


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan", "bypass"])
def test_the_trust_list_is_guarded_the_same_in_its_new_place(home, ws, mode):
    old, new = home / "trusted-folders.json", home / "state" / "trusted-folders.json"
    put(old, "{}")
    put(new, "{}")
    for name, args in (("Read", {}), ("Write", {"content": "x"}), ("Edit", {"old_string": "{", "new_string": "["})):
        assert outcome(ws, name, {"file_path": str(new), **args}, mode) == outcome(ws, name, {"file_path": str(old), **args}, mode), name
    for cmd in ("cp x '{}'", "echo x > '{}'", "ln -sf x '{}'"):
        assert outcome(ws, "Bash", {"command": cmd.format(new)}, mode) == outcome(ws, "Bash", {"command": cmd.format(old)}, mode), cmd
    assert paths.protected_write(new) == paths.protected_write(old)


@pytest.mark.parametrize("rel", ORDINARY)
def test_ordinary_files_stay_readable(home, ws, rel):
    assert outcome(ws, "Read", {"file_path": str(home / rel)}, "default") == "allow"
    assert paths.resolve_in_workspace(ws, str(home / rel))
    assert shell_credential_access(f"cat '{home / rel}'", ws) is None


def test_settings_without_a_key_stay_editable(home, ws):
    put(home / "settings.json", json.dumps({"model": "x", "apiKeyHelper": "get-key --now", "env": {"FOO": "bar", "MY_TOKEN": "${MY_TOKEN}"},
                                            "max_tokens": 1000, "permissions": {"allow": ["Read(src/**)"]}}))
    put(home / "config.toml", 'model = "x"\napi_key = ""\nkey_env = "OPENAI_API_KEY"\n')
    put(home / "mcp.json", json.dumps({"mcpServers": {"a": {"command": "npx", "args": ["-y", "server"], "env": {"API_KEY": "vault:a"}}}}))
    for rel in KEYED:
        assert outcome(ws, "Edit", {"file_path": str(home / rel), "old_string": "a", "new_string": "b"}) == "allow", rel


@pytest.mark.parametrize("text, held", [
    ('{"mcpServers": {"a": {"args": ["--api-key", "madeup123"]}}}', True),
    ('{"mcpServers": {"a": {"url": "https://x.test/?token=madeup123"}}}', True),
    ('{"note": "sk_live_madeupmadeup12"}', True),
    ('{"env": {"API_KEY": "madeup123"', True),            # half-written file
    ('{"theme": "dark"', False),
    ("", False),
])
def test_what_counts_as_a_key(tmp_path, text, held):
    put(tmp_path / "settings.json", text)
    assert storage.holds_key(tmp_path / "settings.json") is held


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_links_to_and_from_a_secret(home, ws, tmp_path):
    (ws / "link").symlink_to(home / "browser_token")
    os.link(home / "vault.json", ws / "hard")
    dotfiles = tmp_path / "dotfiles" / "keys"
    put(dotfiles, f"KEY={FAKE}\n")
    (home / ".env").unlink()
    (home / ".env").symlink_to(dotfiles)
    (ws / "dir").symlink_to(home)
    for p in (ws / "link", ws / "hard", dotfiles, home / ".env", ws / "dir" / "browser_token", ws / ".." / "ws" / "link"):
        assert outcome(ws, "Read", {"file_path": str(p)}) == "deny", p
    for cmd in ("cat link", "cat hard", "cat dir/browser_token"):
        assert outcome(ws, "Bash", {"command": cmd}) == "deny", cmd
    (ws / "link2").symlink_to(home / "state" / "browser_token")
    os.link(home / "state" / "browser_token", ws / "hard2")
    for p in (ws / "link2", ws / "hard2", ws / "dir" / "state" / "browser_token"):
        assert outcome(ws, "Read", {"file_path": str(p)}) == "deny", p
        assert outcome(ws, "Grep", {"pattern": "x", "path": str(p)}) == "deny", p
    for cmd in ("cat link2", "cat hard2", "cat dir/state/browser_token", "cp link2 x", "ln hard2 x"):
        assert outcome(ws, "Bash", {"command": cmd}) == "deny", cmd


@pytest.mark.parametrize("cmd", [
    "cat $AXON_HOME/browser_token", "cat < $AXON_HOME/vault.json", "cd $AXON_HOME; cat browser_token", "cat $AXON_HOME/browser_t*",
    "cat $AXON_HOME/{x,browser_token}", "bash -c 'cat $AXON_HOME/browser_token'", "rg KEY $AXON_HOME", "cp -r $AXON_HOME x",
    "grep -r KEY $AXON_HOME", "ln -s $AXON_HOME x", "mv $AXON_HOME x", "cat $(echo ~)/.axon/browser_token",
    "cat $AXON_HOME/state/browser_token", "cd $AXON_HOME/state; cat browser_token", "cat $AXON_HOME/state/*", "rg KEY $AXON_HOME/state",
    "grep -r KEY $AXON_HOME/state", "cp -r $AXON_HOME/state x", "cp $AXON_HOME/state/browser_token x", "ln $AXON_HOME/state/browser_token x",
    "cat $(echo ~)/.axon/state/browser_token",
])
def test_shell_commands_that_name_a_secret(home, ws, cmd):
    assert outcome(ws, "Bash", {"command": cmd}) == "deny", cmd


def test_searching_the_home_folder_leaves_the_secrets_out(home, ws, monkeypatch):
    found = []
    for rg in (search.find_rg(), None):
        monkeypatch.setattr(search, "find_rg", lambda rg=rg: rg)
        for args in ({"path": str(home)}, {"path": str(home), "glob": "*"}, {"path": str(home.parent)}):
            out = search.GrepTool().run({"pattern": FAKE, "output_mode": "files_with_matches", "head_limit": 500, **args}, tool_ctx(ws))
            assert "MEMORY.md" in out and "SKILL.md" in out
            found += [n for n in [*ALWAYS, *COPIES, *KEYED] if f"{home.name}/{n}\n" in out + "\n"]
        listing = search.GlobTool().run({"pattern": "**/*", "path": str(home), "head_limit": 500}, tool_ctx(ws))
        assert "MEMORY.md" in listing and "browser_token" not in listing
    assert found == []


# ─── the sandbox ────────────────────────────────────────────────────────────

macos = pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sandbox-exec"), reason="macOS sandbox")


def boxed(settings, cmd: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(sandbox.wrap_argv(["/bin/sh", "-c", cmd], settings), cwd=cwd, capture_output=True, text=True, timeout=30)


@macos
def test_sandbox_hides_every_secret_even_from_code(home, ws):
    s = SimpleNamespace(sandbox_enabled=True, workspace=ws, additional_dirs=[], sandbox_allow_network=False)
    for rel in [*ALWAYS, *COPIES, *KEYED]:
        assert FAKE not in boxed(s, f"cat '{home / rel}'", ws).stdout, rel
    ok = boxed(s, f"cat '{home / 'memory/MEMORY.md'}'", ws)
    assert ok.returncode == 0 and FAKE in ok.stdout


@macos
def test_sandbox_holds_when_the_axon_home_is_in_a_writable_folder(home, ws):
    # tmp_path is inside the temp dir, which the sandbox lets commands write to
    s = SimpleNamespace(sandbox_enabled=True, workspace=ws, additional_dirs=[], sandbox_allow_network=False)
    for cmd in (f"mv '{home}' moved; cat moved/browser_token", f"mv '{home.parent}' moved; cat moved/{home.name}/browser_token",
                f"ln '{home}/browser_token' x; cat x", f"cp '{home}/browser_token' x; cat x", f"ln -s '{home}' d; cat d/browser_token",
                f"ln '{home}/state/browser_token' y; cat y", f"cp '{home}/state/browser_token' y; cat y",
                f"mv '{home}/state' s; cat s/browser_token", f"ln -s '{home}/state' e; cat e/browser_token"):
        assert FAKE not in boxed(s, cmd, ws).stdout, cmd
    assert (home / "browser_token").is_file()


# ─── SEC-5: letter case and Unicode form ────────────────────────────────────

def ignores_case(folder: Path) -> bool:
    (folder / "CaseProbe").write_text("", encoding="utf-8")
    return (folder / "caseprobe").exists()


def spellings(rel: str) -> list[str]:
    """Upper and mixed case, plus letters that only some file systems treat as an ASCII letter (long s, Kelvin sign)."""
    out = [rel.upper(), rel.title(), rel.replace("s", "\u017f", 1), rel.replace("k", "\u212a", 1)]
    return [x for x in dict.fromkeys(out) if x != rel]


HOME_STORES = [".ssh/id_rsa", ".aws/credentials", ".config/gh/a", ".kube/a", ".netrc"]


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("rel", [*HOME_STORES, *(f"AX/{n}" for n in storage.SECRET_HOME_FILES)])
def test_spelling_gives_the_decision_the_disk_gives(home, ws, rel, exists):
    base = home if rel.startswith("AX/") else Path.home()
    rel = rel.removeprefix("AX/")
    if exists:
        put(base / rel, FAKE)
    else:
        (base / rel).unlink(missing_ok=True)
    same = ignores_case(home)
    assert outcome(ws, "Read", {"file_path": str(base / rel)}) == "deny"
    for other in spellings(rel):
        p = base / other
        if exists and not other.isascii():
            same = p.exists()
        elif not other.isascii():
            continue
        for name, args in (("Read", {"file_path": str(p)}), ("Write", {"file_path": str(p), "content": "x"}),
                           ("Edit", {"file_path": str(p), "old_string": "a", "new_string": "b"}), ("Bash", {"command": f"cat '{p}'"})):
            assert (outcome(ws, name, args) == "deny") is same, (name, other)


@pytest.mark.parametrize("rel", [".git/hooks/pre-commit", ".axon/settings.json", ".claude/settings.json", ".zshrc", ".config/git/config", ".vscode/tasks.json"])
def test_protected_writes_ask_under_any_spelling(ws, rel):
    same = ignores_case(ws)
    for other in (rel, rel.upper(), rel.title()):
        got = outcome(ws, "Write", {"file_path": other, "content": "x"}, "acceptEdits")
        assert got == ("ask" if same or other == rel else "allow"), other
    if rel.startswith(".git/"):
        for other in (rel, rel.upper()):
            if same or other == rel:
                with pytest.raises(PermissionDenied):
                    paths.resolve_in_workspace(ws, other)
            else:
                assert paths.resolve_in_workspace(ws, other)


def test_workspace_and_rules_follow_the_disk(ws):
    same = ignores_case(ws)
    put(ws / "secrets" / "a.txt", "x")
    other = ws.parent / "WS"
    assert paths.is_within(ws, other / "secrets/a.txt") is same
    assert paths.is_within(ws, other / "new" / "b.txt") is same
    assert not paths.is_within(ws, ws.parent / "ws2")
    e = PermissionEngine(Settings(workspace=ws, mode="bypass"))
    e.add_session_rule("deny", "Read(secrets/**)")
    read = create_default_registry().get("Read")
    assert e.check(read, {"file_path": "secrets/a.txt"}).outcome == "deny"
    assert e.check(read, {"file_path": "SECRETS/A.txt"}).outcome == ("deny" if same else "allow")
    e = PermissionEngine(Settings(workspace=ws, mode="default"))
    e.add_session_rule("allow", "Write(secrets/**)")
    assert e.check(create_default_registry().get("Write"), {"file_path": "SECRETS/A.txt", "content": "x"}).outcome == "ask"


def test_removing_the_workspace_asks_under_any_spelling(ws):
    same = ignores_case(ws)
    assert outcome(ws, "Bash", {"command": f"rm -rf '{ws}'"}) == "ask"
    assert outcome(ws, "Bash", {"command": f"rm -rf '{ws.parent / 'WS'}'"}) == ("ask" if same else "allow")


def test_unicode_forms_of_one_name(ws):
    nfc, nfd = "caf\u00e9", "cafe\u0301"
    (ws / nfc).mkdir()
    assert paths.is_within(ws / nfc, ws / nfd / "a.txt") is (ws / nfd).exists()


def test_ordinary_folders_named_like_a_store_are_left_alone(ws):
    put(ws / "src" / "Shadow" / "index.tsx", "x")
    assert outcome(ws, "Read", {"file_path": "src/Shadow/index.tsx"}, "default") == "allow"


@macos
def test_files_cannot_be_opened_by_number(home, ws):
    st = (home / "browser_token").stat()
    assert outcome(ws, "Read", {"file_path": f"/.vol/{st.st_dev}/{st.st_ino}"}) == "deny"
