"""Dashboard Vault panel: routes under ``/api/vault`` and the Settings tab that uses them.

Metadata only goes out (name, type, bound server, dates, archived). A value comes in through ``set`` / ``rotate`` and is
never returned, logged or echoed in an error. The routes run after the Host, cookie and Origin checks of the HTTP
layer and are refused on the phone listener (dash_phone_rules.ROUTES). Migration and the
backend choice stay in the terminal (/vault migrate, /vault backend).
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

from typing import Any

from axon.features import vault
from axon.features.dash_common import DashError


def _s(body: dict[str, Any], key: str, limit: int = 4096) -> str:
    v = body.get(key, "")
    return v.strip()[:limit] if isinstance(v, str) else ""


def get(srv: Any, route: str, qs: dict[str, str]) -> Any | None:
    if route != "/api/vault":
        return None
    s = vault.status()
    return {"backend": s["backend"], "label": s["label"], "protected": s["protected"], "warning": s["warning"],
            "items": vault.list_items(), "plaintext": [{"kind": p["kind"], "name": p["name"]} for p in s["plaintext"]],
            "types": list(vault.TYPES)}


def post(srv: Any, route: str, body: dict[str, Any]) -> Any | None:
    if not route.startswith("/api/vault/"):
        return None
    action = route[len("/api/vault/"):]
    name = _s(body, "name", 128)
    try:
        if action == "set":
            m = vault.set_secret(name, _s(body, "value"), type=_s(body, "type", 32) or "generic", bound=_s(body, "bound") or None)
            return {"ok": True, "item": m}
        if action == "rotate":
            return {"ok": True, "item": vault.rotate(name, _s(body, "value"))}
        if action == "archive":
            return {"ok": True, "item": vault.archive(name, body.get("archived") is not False)}
        if action == "delete":
            return {"ok": vault.delete(name)}
        if action == "validate":
            return vault.validate_oauth(name)
    except vault.VaultError as e:
        raise DashError(str(e), 400)
    return None


JS_VAULT = web_file("js/vault.js")
