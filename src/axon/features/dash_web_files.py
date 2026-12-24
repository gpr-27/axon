"""The dashboard's scripts and style sheets live as real files in ``web/``; this reads one of them."""
from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).parent / "web"


def web_file(rel: str) -> str:
    return (_ROOT / rel).read_text(encoding="utf-8")
