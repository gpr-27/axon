"""
One sign-in for several connectors of the same provider.

Google has a server of its own for every Workspace service, and all of them accept a sign-in of the same OAuth client. The catalog
says which connectors belong together: they ask for the same client ID. Only a server with exactly the catalog's address counts, so
a server from your files or from a project whose address merely looks like one of them never gets a token.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from axon.errors import ToolError
from axon.mcp.config import MCPConfig, ServerSpec
from axon.mcp.oauth import OAuthError, OAuthManager, TokenStore, catalog_entry, endpoint_key, sign_in_missing


def _permissions(spec: ServerSpec) -> list[str]:
    return str(spec.oauth.get("scopes") or "").split()


def _provider(spec: ServerSpec) -> str:
    """The name of the client ID this connector asks for, '' when it cannot share a sign-in."""
    if set(spec.oauth) - {"clientId", "scopes", "callbackPort"} or spec.has_authorization_header or spec.headers_helper:
        return ""                   # it signs in its own way
    entry = catalog_entry(spec) if spec.oauth.get("clientId") and _permissions(spec) else None
    return next((v.name for v in entry.env_vars if v.target == "client_id"), "") if entry else ""


def partners(spec: ServerSpec, workspace: Path) -> list[ServerSpec]:
    """The other installed connectors that can use one sign-in together with ``spec``."""
    provider = _provider(spec)
    found: dict[str, ServerSpec] = {}
    for other in MCPConfig(workspace).load_specs().values():
        other = other.resolved(workspace)
        if provider and _provider(other) == provider and other.oauth["clientId"] == spec.oauth["clientId"] \
                and other.approval == "approved" and not other.disabled and endpoint_key(other) != endpoint_key(spec):
            found.setdefault(endpoint_key(other), other)
    return list(found.values())


def signed_out(specs: list[ServerSpec]) -> list[ServerSpec]:
    """Those without a sign-in that works. One that ran out is renewed first: only the provider knows whether it still can be."""
    if not specs:
        return []
    with ThreadPoolExecutor(len(specs)) as pool:
        works = list(pool.map(lambda s: bool(OAuthManager(s).auth_headers()), specs))
    return [s for s, ok in zip(specs, works) if not ok]


def reuse(spec: ServerSpec, workspace: Path) -> bool:
    """Give a connector the sign-in of another one that already has every permission it needs."""
    if not sign_in_missing(spec):
        return False
    store = TokenStore()
    for other in partners(spec, workspace):
        record = store.get(endpoint_key(other))
        granted = set(str((record.get("tokens") or {}).get("scope") or "").split())
        if set(_permissions(spec)) <= granted and not signed_out([other]):
            record = store.get(endpoint_key(other))
            store.update(endpoint_key(spec), name=spec.name, client=record["client"], tokens=record["tokens"])
            return True
    return False


def sign_in(specs: list[ServerSpec], **options: Any) -> dict[str, list[str]]:
    """Sign in once for all of these partners and keep the result for each one's own address, so that each renews it by itself.
    Returns the permissions that were not given, by server; one that got none of its permissions stays signed out.
    ``options`` are those of :meth:`OAuthManager.authorize`.

    shortcut: every connector keeps a copy of the refresh token, which Google allows. A provider that replaces it at each renewal
    would need the new one written to all of them."""
    asked = list(specs)
    while True:
        wanted = list(dict.fromkeys(p for s in asked for p in _permissions(s)))
        together = ServerSpec(name=" ".join(s.name for s in asked), type=asked[0].type, url=asked[0].url,
                              oauth={**asked[0].oauth, "scopes": " ".join(wanted)})
        try:
            client, tokens = OAuthManager(together).authorize(shared=True, **options)
            break
        except OAuthError as e:     # the provider does not know a permission: go on without the connectors that need it
            refused = [s for s in asked if e.code == "invalid_scope" and any(p in str(e) for p in _permissions(s))]
            if not refused or len(refused) == len(asked):
                raise
            asked = [s for s in asked if s not in refused]
    granted = set(str(tokens.get("scope") or " ".join(wanted)).split())
    store, lacking = TokenStore(), {}
    for s in specs:
        lacking[s.name] = [p for p in _permissions(s) if p not in granted]
        if len(lacking[s.name]) < len(_permissions(s)):
            store.update(endpoint_key(s), name=s.name, client=client, tokens={**tokens, "scope": " ".join(sorted(granted))})
    return lacking


def test_call(conn: Any) -> str:
    """Why the server refuses a call, '' when one works or there is none to try. Listing tools proves nothing about a sign-in
    (Google lists them for anyone), so this calls the harmless tool the catalog names: read-only and without inputs."""
    entry = catalog_entry(conn.spec)
    tool = next((t for t in conn.tools if t.get("name") == entry.setup.try_tool), None) if entry and entry.setup.try_tool else None
    if tool is None or (tool.get("annotations") or {}).get("readOnlyHint") is not True or (tool.get("inputSchema") or {}).get("required"):
        return ""
    try:
        conn.call_tool(tool["name"], {})
    except ToolError as e:
        return str(e)
    return ""


# ─── from the web page and the Chrome panel ─────────────────────────────────

PAGE_TIMEOUT = 600.0                                # somebody has to choose an account and read what is asked for
_from_pages: dict[str, dict[str, Any]] = {}         # endpoint -> the last sign-in that was started from a page
_from_pages_lock = threading.Lock()


def group(spec: ServerSpec) -> str:
    """The same text for connectors that one sign-in can cover, '' for one that has its own."""
    provider = _provider(spec)
    return f"{provider} {spec.oauth['clientId']}" if provider else ""


def from_page(name: str, workspace: Path, connect: Callable[[ServerSpec], Any], together: bool = False) -> dict[str, str]:
    """Start a sign-in and return the address of the provider's page, which the calling page opens itself. The rest happens
    here when the person comes back from there, and *connect* is called for each connector. *together*: also for the
    provider's other connectors that need one. ``problem`` says how it ended."""
    spec = MCPConfig(workspace).load_specs().get(name)
    if spec is None or spec.disabled or spec.approval != "approved" or not spec.remote:
        return {"url": "", "error": f"'{name}' is not a connector that is switched on and needs a sign-in."}
    spec = spec.resolved(workspace)
    with _from_pages_lock:
        run = _from_pages.get(endpoint_key(spec))
        if run is None or run["done"].is_set() or run["together"] != together:      # else its page still waits: open it again
            run = _from_pages[endpoint_key(spec)] = {"url": "", "opened": "", "error": "", "together": together,
                                                     "ready": threading.Event(), "done": threading.Event()}
            threading.Thread(target=_finish_for_page, args=(run, spec, workspace, connect), name="mcp-page-sign-in", daemon=True).start()
    run["ready"].wait(30)
    run["opened"] = run["url"]
    return {"url": run["url"], "error": run["error"] or ("" if run["url"] else "The provider did not answer. Try again.")}


def _finish_for_page(run: dict[str, Any], spec: ServerSpec, workspace: Path, connect: Callable[[ServerSpec], Any]) -> None:
    def show(url: str) -> bool:
        run["url"] = url
        run["ready"].set()
        return True
    try:
        others = signed_out(partners(spec, workspace)) if run["together"] else []
        if others:
            lacking = sign_in([spec, *others], opener=show, timeout=PAGE_TIMEOUT)
            run["error"] = " ".join(f"Not allowed for {name}: {', '.join(p.rsplit('/', 1)[-1] for p in some)}."
                                    for name, some in lacking.items() if some)
        else:
            OAuthManager(spec).login(opener=show, timeout=PAGE_TIMEOUT)
        for one in (spec, *others):
            connect(one)
    except Exception as e:  # noqa: BLE001 - the page shows it
        run["error"] = str(e).replace("authorization failed:", "The sign-in did not work:") or type(e).__name__
    finally:
        run["done"].set()
        run["ready"].set()


def problem(spec: ServerSpec) -> str:
    """What the page has to say about the last sign-in it started: '' while it runs, after a good one and without one."""
    run = _from_pages.get(endpoint_key(spec))
    if run is None:
        return ""
    if run["done"].is_set():
        return run["error"]
    return "The provider refused one of the permissions. Press the same button again to go on without it." if run["url"] != run["opened"] else ""
