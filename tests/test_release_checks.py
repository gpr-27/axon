"""A release can never ship secrets or stray files (scripts/check_release.py, security audit SEC-19).

The planted keys are put together at run time: this file ships in the sdist, which the check scans.
"""
from __future__ import annotations

import importlib.util
import io
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_scripts_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load("check_release")

FAKE_KEY = "sk-ant-" + "api03-" + "Zq7Rk2Vn9Tx4Lm8Pc3Wd6Hs1Jf5Bg0Ya"
CLEAN = {"axon/__init__.py": b"x = 1\n", "axon/browser_extension/content.js": b"// ok\n"}


def wheel(tmp_path: Path, files: dict[str, bytes]) -> Path:
    path = tmp_path / "axon_terminal-1.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


def sdist(tmp_path: Path, files: dict[str, bytes], link: str = "") -> Path:
    path = tmp_path / "axon_terminal-1.0.tar.gz"
    with tarfile.open(path, "w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(f"axon_terminal-1.0/{name}")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        if link:
            info = tarfile.TarInfo(f"axon_terminal-1.0/{link}")
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/hosts"
            t.addfile(info)
    return path


def test_clean_archives_pass(tmp_path):
    assert check.check_archive(wheel(tmp_path, CLEAN)) == []
    assert check.check_archive(sdist(tmp_path, {"README.md": b"hi\n", "src/axon/CHANGELOG.md": b"## 1\n"})) == []


@pytest.mark.parametrize("make,name", [(wheel, "axon/features/notes.py"), (sdist, "src/axon/features/notes.py")])
def test_planted_fake_key_fails_without_printing_it(tmp_path, make, name):
    found = check.check_archive(make(tmp_path, {name: f"# one\nKEY = '{FAKE_KEY}'\n".encode()}))
    assert [(f.path, f.line, f.kind) for f in found] == [(name, 2, "Anthropic API key")]
    assert FAKE_KEY not in str(found[0]) and FAKE_KEY[7:] not in repr(found)


@pytest.mark.parametrize("name", [
    "axon/.env", "axon/server.pem", "axon/notes.md", "axon/.playwright-mcp/page.json", "axon/browser_extension/key.pem",
    "axon/features/dump.json", "stray.py", "../outside.py",
])
def test_stray_file_fails(tmp_path, name):
    found = check.check_archive(wheel(tmp_path, {**CLEAN, name: b"nothing secret\n"}))
    assert [(f.path, f.kind) for f in found] == [(name, "file is not on the allow-list")]


def test_stray_and_link_in_sdist_fail(tmp_path):
    found = check.check_archive(sdist(tmp_path, {".DS_Store": b"\0"}, link="src/axon/link.py"))
    assert {(f.path, f.kind) for f in found} == {
        (".DS_Store", "file is not on the allow-list"), ("src/axon/link.py", "link or special file"),
    }


def test_untracked_file_with_an_allowed_name_fails(tmp_path):
    found = check.check_archive(wheel(tmp_path, {**CLEAN, "axon/scratch.py": b"1\n", "axon/CHANGELOG.md": b"## 1\n"}),
                                tracked={f"src/{n}" for n in CLEAN})
    assert [(f.path, f.kind) for f in found] == [("axon/scratch.py", "file is not tracked by git")]


def test_listed_fake_passes(tmp_path, monkeypatch):
    archive = wheel(tmp_path, {"axon/a.py": FAKE_KEY.encode()})
    monkeypatch.setattr(check, "KNOWN_FAKES", frozenset({check.check_archive(archive)[0].digest}))
    assert check.check_archive(archive) == []


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="gitleaks is not installed")
def test_gitleaks_finding_names_the_member_and_not_the_value(tmp_path):
    value = "q8Zr3Kt6" + "Wm1Xv9Bn4Lp7Hs2Df5Gj0Cy"
    archive = wheel(tmp_path, {**CLEAN, "axon/conf.py": f'api_key = "{value}"\n'.encode()})
    found = check.check_archive(archive, gitleaks=shutil.which("gitleaks"))
    assert [(f.path, f.line) for f in found] == [("axon/conf.py", 1)]
    assert found[0].kind.startswith("gitleaks ") and value not in str(found[0])


def test_command_exit_codes(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(check, "tracked_files", lambda: {"src/axon/__init__.py", "README.md"})
    monkeypatch.setattr(check.shutil, "which", lambda name: None)
    whl = wheel(tmp_path, {"axon/__init__.py": b""})
    tar = sdist(tmp_path, {"README.md": b""})
    assert check.main([str(whl), str(tar)]) == 0
    assert check.main([str(whl)]) == 2  # a release has both
    wheel(tmp_path, {"axon/__init__.py": FAKE_KEY.encode()})
    assert check.main([str(whl), str(tar)]) == 1
    assert FAKE_KEY not in "".join(capsys.readouterr())


def test_real_build_passes(tmp_path):
    if not shutil.which("uv"):
        pytest.skip("uv is not installed; CI's package job checks a real build")
    tracked = check.tracked_files(ROOT)
    if tracked is None:
        pytest.skip("not a git checkout")
    source = tmp_path / "source"  # a copy, so the build leaves nothing in the checkout
    for name in tracked:
        if (ROOT / name).is_file():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, source / name)
    dist = tmp_path / "dist"
    built = subprocess.run(["uv", "build", "--quiet", "--out-dir", str(dist)], cwd=source,
                           capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    files = sorted(f for f in dist.iterdir() if f.name.endswith((".whl", ".tar.gz")))
    assert len(files) == 2
    assert [str(f) for f in check.check(files, tracked, shutil.which("gitleaks"))] == []


def test_release_script_runs_the_check_before_anything_else_is_installed(monkeypatch, tmp_path):
    release = _load("release")
    ran: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        ran.append(cmd)
        if "scripts/check_release.py" in cmd:
            raise SystemExit(1)  # what run() does when the check fails

    monkeypatch.setattr(release, "run", fake_run)
    monkeypatch.setattr(release, "twine_cmd", lambda: ["twine"])
    files = [tmp_path / "a.whl", tmp_path / "a.tar.gz"]
    with pytest.raises(SystemExit):
        release.verify(files, "1.0")
    assert ran[-1] == [sys.executable, "scripts/check_release.py", *map(str, files)]
    source = (ROOT / "scripts" / "release.py").read_text(encoding="utf-8")
    main = source[source.index("def main"):]
    assert main.index("verify(files") < main.index("upload(files")


def test_workflows_pin_actions_to_commits():
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        uses = re.findall(r"uses:\s*(.+)", workflow.read_text(encoding="utf-8"))
        assert uses
        for line in uses:
            assert re.fullmatch(r"[\w.\-/]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", line.strip()), f"{workflow.name}: {line}"


def test_every_file_of_the_package_is_in_the_wheel() -> None:
    """A new folder without a package-data glob ships a broken extension or web page."""
    import re

    root = Path(__file__).resolve().parents[1]
    text = (root / "pyproject.toml").read_text(encoding="utf-8").split("[tool.setuptools.package-data]")[1].split("\n[")[0]
    listed = set()
    for package, globs in re.findall(r'^"([\w.]+)" = \[(.*)\]$', text, re.M):
        folder = root / "src" / Path(*package.split("."))
        listed |= {f for g in re.findall(r'"([^"]+)"', globs) for f in folder.glob(g)}
    files = {f for f in (root / "src" / "axon").rglob("*") if f.is_file() and f.suffix not in (".py", ".pyc") and not f.name.startswith(".")}
    assert sorted(str(f.relative_to(root)) for f in files - listed) == []
