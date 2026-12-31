"""Fixtures for the browser tests of the dashboard. Everything skips, with the reason, when no test browser is installed."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

import pytest

_HERE = Path(__file__).resolve().parent
for _p in (_HERE.parent / "e2e", _HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from cdp import Browser, why_unavailable  # noqa: E402


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    why = why_unavailable()
    for item in items:
        if _HERE in Path(str(item.fspath)).resolve().parents:
            item.add_marker(pytest.mark.e2e)
            if why:
                item.add_marker(pytest.mark.skip(reason=why))


@pytest.fixture(scope="session")
def browser(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Browser]:
    if why := why_unavailable():                 # the scenarios use this fixture too
        pytest.skip(why)
    b = Browser(tmp_path_factory.mktemp("browser-profile"))
    yield b
    b.close()


@pytest.fixture(scope="module")
def app(tmp_path_factory: pytest.TempPathFactory) -> Iterator["App"]:  # noqa: F821
    from app import App
    a = App(tmp_path_factory.mktemp("dash"))
    yield a
    a.close()
