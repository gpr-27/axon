"""scripts/check_catalog.py: the shipped catalog passes the offline check, and the check finds what it is for."""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

from axon.marketplace import catalog

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_catalog.py"
_spec = importlib.util.spec_from_file_location("check_catalog", SCRIPT)
check = importlib.util.module_from_spec(_spec)
sys.modules["check_catalog"] = check
_spec.loader.exec_module(check)


def no_network(url: str, timeout: float) -> int:
    raise AssertionError(f"asked for {url} without --online")


def test_the_shipped_catalog_is_fine(capsys) -> None:
    assert check.main([], fetch=no_network) == 0
    assert "Catalog files are fine" in capsys.readouterr().out


def broken(tmp_path: Path, tab: str, change) -> list[str]:
    data = tmp_path / "data"
    shutil.copytree(catalog.DATA_DIR, data)
    file = data / f"{tab}.json"
    content = json.loads(file.read_text(encoding="utf-8"))
    change({raw["id"]: raw for raw in content[tab]}, content[tab])
    file.write_text(json.dumps(content), encoding="utf-8")
    assert check.main(["--data", str(data)], fetch=no_network) == 1
    return check.structure_problems(data)


@pytest.mark.parametrize("tab, change, expected", [
    ("connectors", lambda by, items: items.append(dict(items[0])), "duplicate id"),
    ("connectors", lambda by, items: by["github"].update(headers={"Authorization": "Bearer ${OTHER_TOKEN}"}), "${OTHER_TOKEN}"),
    ("connectors", lambda by, items: by["github"].update(headers={}), "never uses it"),
    ("connectors", lambda by, items: by["gmail"]["setup"].update(steps=[]), "steps is empty"),
    ("connectors", lambda by, items: by["vercel"].update(url="http://mcp.vercel.com"), "https"),
    ("connectors", lambda by, items: by["google-workspace"]["includes"].append("nope"), "includes 'nope'"),
    ("plugins", lambda by, items: items[1]["source"].pop("sha"), "not pinned"),
    ("plugins", lambda by, items: items[1].update(id="github"), "a connector has the same id"),
    ("skills", lambda by, items: next(i for i in items if i["kind"] == "github").pop("sha"), "not pinned"),
])
def test_mistakes_are_found(tab: str, change, expected: str, tmp_path: Path) -> None:
    assert any(expected in line for line in broken(tmp_path, tab, change))


def test_an_unreadable_file_is_a_problem_not_a_crash(tmp_path: Path) -> None:
    shutil.copytree(catalog.DATA_DIR, tmp_path / "data")
    (tmp_path / "data" / "skills.json").write_text("{ nope")
    assert check.main(["--data", str(tmp_path / "data")], fetch=no_network) == 1


def test_online_asks_every_address_once_and_fails_only_for_broken_ones(capsys) -> None:
    asked: list[str] = []

    def fetch(url: str, timeout: float) -> int:
        asked.append(url)
        if "vercel.com" in url:
            raise OSError("no such host")
        return 429 if "npmjs" in url else 401 if url == "https://mcp.slack.com/mcp" else 200
    assert check.main(["--online"], fetch=fetch) == 1
    out = capsys.readouterr().out
    assert len(asked) == len(set(asked)) == len(check.addresses()) and "no such host" in out
    assert "mcp.slack.com/mcp" not in out and "unsure" in out and "Nothing was signed in to" in out
    assert check.main(["--online"], fetch=lambda url, timeout: 200) == 0


@pytest.mark.parametrize("kind, status, expected", [
    ("server", 401, "ok"), ("server", 405, "ok"), ("server", 404, "broken"), ("page", 200, "ok"), ("page", 404, "broken"),
    ("page", 403, "unsure"), ("source", 503, "unsure"), ("package", 404, "broken")])
def test_what_a_status_means(kind: str, status: int, expected: str) -> None:
    assert check.verdict(kind, status) == expected


def test_package_pages() -> None:
    assert check.package_url("npx", ["-y", "@playwright/mcp@latest"]) == "https://registry.npmjs.org/@playwright%2Fmcp"
    assert check.package_url("npx", ["chrome-devtools-mcp@latest"]) == "https://registry.npmjs.org/chrome-devtools-mcp"
    assert check.package_url("uvx", ["mcp-server-git", "--repository", "."]) == "https://pypi.org/pypi/mcp-server-git/json"
    assert check.package_url("docker", ["run"]) == ""
