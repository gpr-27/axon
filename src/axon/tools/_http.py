"""
Shared, size-capped HTTP fetching for WebFetch/WebSearch, plus HTML → markdown-ish text.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import time
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from axon import interruptible
from axon.errors import ToolError

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 Axon/1.0"
)
_PLAIN_HEADERS = ("User-Agent", "Accept", "Accept-Language")
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
MAX_DOWNLOAD_S = 90.0        # the whole body: a server that sends one byte now and then never meets the per-read timeout

# Test hook: an httpx transport (e.g. httpx.MockTransport) used instead of the network.
_TRANSPORT: httpx.BaseTransport | None = None


def is_offline() -> bool:
    """AXON_OFFLINE=1 (true/yes/on) disables all web access from tools."""
    return os.environ.get("AXON_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on")


def _loopback_host(host: str) -> bool:
    """``localhost`` or a literal loopback address. Any other name ("127.evil.com") is a public name, whatever it resolves to."""
    host = host.lower().rstrip(".")
    ip = _address(host)
    return host == "localhost" or (ip is not None and ip.is_loopback)


def _is_loopback(url: str) -> bool:
    return _loopback_host(urlparse(url).hostname or "")


def ensure_online(tool: str, url: str = "") -> None:
    """Fail fast, without touching the network, when offline mode is on. Loopback URLs and the
    test transport are not the network."""
    if _TRANSPORT is None and is_offline() and not (url and _is_loopback(url)):
        raise ToolError(f"{tool} failed: offline mode (AXON_OFFLINE is set); no network request was made. "
                        "Unset AXON_OFFLINE to allow it.")


def _resolve_ips(host: str) -> list[str]:
    """Every address `host` resolves to, in the system's order of preference; empty when it does not resolve."""
    try:
        return list(dict.fromkeys(str(ai[4][0]) for ai in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)))
    except (OSError, UnicodeError):
        return []


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP address written in ``text`` (an IPv4 address inside an IPv6 one is unwrapped), or None for a name."""
    try:
        a = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(a, ipaddress.IPv6Address):
        # On an IPv6-only network (many phone hotspots) every IPv4 site has such an address: the IPv4 one is in its end.
        return a.ipv4_mapped or (ipaddress.IPv4Address(int(a) & 0xFFFFFFFF) if a in _NAT64 else a)
    return a


def _blocked_address(ip: str) -> bool:
    """Loopback, private, link-local, CGNAT, reserved, multicast and unspecified addresses, and IPv6 addresses
    that carry an IPv4 address to a relay."""
    a = _address(ip)
    if a is None:
        return True
    if isinstance(a, ipaddress.IPv6Address) and (a.sixtofour is not None or a.teredo is not None
                                                 or a in ipaddress.ip_network("64:ff9b:1::/48")):      # NAT64 for local use
        return True
    return (a.is_loopback or a.is_private or a.is_link_local or a.is_reserved or a.is_multicast or a.is_unspecified
            or (isinstance(a, ipaddress.IPv4Address) and a in ipaddress.ip_network("100.64.0.0/10")))


# The owner's two switches. A project's .env or settings cannot set them (config._PROJECT_FORBIDDEN_ENV).
LOCAL_ENV = "AXON_FETCH_LOCAL"               # ports of dev servers on this computer that may be fetched: "3000,8080" or "all"
TRUST_PROXY_ENV = "AXON_FETCH_TRUST_PROXY"   # "1": the proxy looks names up and decides which addresses are reachable


def _local_port_allowed(port: int) -> bool:
    items = {v.strip().rsplit(":", 1)[-1].lower() for v in os.environ.get(LOCAL_ENV, "").split(",")}
    return "all" in items or str(port) in items


def _proxy_for(url: httpx.URL) -> str:
    """The proxy the environment or the system sets for ``url``; "" for a direct connection."""
    found = urllib.request.getproxies()
    proxy = found.get(url.scheme) or found.get("all") or ""
    if not proxy or urllib.request.proxy_bypass(f"{url.host}:{_port(url)}"):
        return ""
    return proxy if "://" in proxy else f"http://{proxy}"


def _port(url: httpx.URL) -> int:
    return url.port or (443 if url.scheme == "https" else 80)


class _CheckedTransport(httpx.BaseTransport):
    """Looks a name up once, checks every address, and connects to a checked address.

    httpx would look the name up again to connect, and a hostile DNS server can answer differently the second time.
    The request keeps its Host header, and the certificate is checked against the name. Every redirect is a new
    request and comes through here too. One object serves one fetch: it remembers whether the chain left this computer."""

    MAX_ADDRESSES = 4       # how many addresses of one name are tried

    def __init__(self) -> None:
        self._only_local = True
        self._tls_name = ""
        self._inner: dict[str, httpx.BaseTransport] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ("http", "https"):
            raise httpx.UnsupportedProtocol(f"'{url.scheme}' addresses cannot be fetched", request=request)
        host = url.raw_host.decode("ascii").lower().rstrip(".")
        if not host:
            raise ToolError(f"Invalid URL '{url}': no host.")
        ensure_online("Web access", str(url))        # a redirect may leave this computer
        local = _loopback_host(host)
        ips = self._checked_ips(url, host, local)
        self._only_local = self._only_local and local
        if _TRANSPORT is not None:
            return _TRANSPORT.handle_request(request)
        self._tls_name = host
        proxy = "" if local else _proxy_for(url)
        if proxy and os.environ.get(TRUST_PROXY_ENV, "").strip().lower() in ("1", "true", "yes", "on"):
            return self._via(proxy).handle_request(request)
        if proxy and not ips:
            raise ToolError(f"Cannot fetch {url}: this computer cannot look up {host}, so its address cannot be checked. If your "
                            f"proxy looks names up and blocks internal addresses, set {TRUST_PROXY_ENV}=1.")
        if not ips:
            raise httpx.ConnectError(f"{host} could not be found", request=request)
        if proxy and url.scheme == "http" and not proxy.lower().startswith("socks"):
            # An HTTP proxy replaces the Host header with the address it is given, so the site would not be recognised.
            raise ToolError(f"Cannot fetch {url} through your proxy: a plain http:// address cannot be checked there. Use the "
                            f"https:// address, or set {TRUST_PROXY_ENV}=1 if the proxy itself blocks internal addresses.")
        failure: httpx.TransportError | None = None
        for ip in ips[:self.MAX_ADDRESSES]:
            pinned = httpx.Request(request.method, url.copy_with(host=ip), headers=request.headers, stream=request.stream,
                                   extensions=request.extensions)
            try:
                return self._via(proxy).handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                failure = e
            except httpx.ProxyError as e:
                raise ToolError(f"Cannot fetch {url}: the proxy refused the connection ({e}). If it accepts only names and blocks "
                                f"internal addresses itself, set {TRUST_PROXY_ENV}=1.") from e
        assert failure is not None
        raise failure

    def _checked_ips(self, url: httpx.URL, host: str, local: bool) -> list[str]:
        if _address(host) is not None:
            ips = [host]
        elif _TRANSPORT is not None:
            ips = ["127.0.0.1"] if local else []        # the test transport has no DNS
        else:
            ips = _resolve_ips(host)
        for ip in ips:
            a = _address(ip)
            if a is not None and a.is_loopback:
                if not (local and self._only_local):
                    raise ToolError(f"Refusing to fetch {url}: it leads to this computer ({ip}). A public page or name may not do that.")
                if not _local_port_allowed(_port(url)):
                    raise ToolError(f"Refusing to fetch {url}: it is a server on this computer. To allow a local dev server, its owner "
                                    f"starts Axon with {LOCAL_ENV}={_port(url)} (several ports with commas, or \"all\").")
            elif _blocked_address(ip):
                raise ToolError(
                    f"Refusing to fetch {url}: {host} is a private, link-local or internal address ({ip}). "
                    f"Only public hosts can be fetched."
                )
        return ips

    def _via(self, proxy: str) -> httpx.BaseTransport:
        """The real transport. Connections are not kept: one opened for a site must not serve another on the same address."""
        if proxy not in self._inner:
            tls = httpx.create_ssl_context()
            wrap_socket, wrap_bio = tls.wrap_socket, tls.wrap_bio
            # The address in the URL is a number, so the name to ask for and to verify is given here. (httpcore's
            # sni_hostname does the same, but not through an HTTP proxy.)
            tls.wrap_socket = lambda sock, **kw: wrap_socket(sock, **{**kw, "server_hostname": self._tls_name})  # type: ignore[method-assign]
            tls.wrap_bio = lambda i, o, **kw: wrap_bio(i, o, **{**kw, "server_hostname": self._tls_name})  # type: ignore[method-assign]
            try:
                self._inner[proxy] = httpx.HTTPTransport(verify=tls, proxy=proxy or None,
                                                         limits=httpx.Limits(max_keepalive_connections=0))
            except (ImportError, ValueError, httpx.InvalidURL) as e:
                raise ToolError("Your proxy setting cannot be used: Axon needs an http://, https:// or socks5:// proxy address, "
                                "and the 'socksio' package for socks5.") from e
        return self._inner[proxy]

    def close(self) -> None:
        for t in self._inner.values():
            t.close()


@dataclass
class FetchResult:
    url: str            # final URL after redirects
    status: int
    content_type: str
    text: str
    truncated: bool
    raw: bytes = b""


def fetch(
    url: str,
    *,
    method: str = "GET",
    data: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = DEFAULT_MAX_BYTES,
    body: Any = None,
) -> FetchResult:
    """Fetch a URL with redirects, a timeout and a hard byte cap. Raises ToolError. *body* is sent as JSON.

    The request runs on a helper thread: a socket read blocks Esc until it returns, and a slow
    server can take the whole timeout per read."""
    ensure_online("Web access", url)
    hdrs = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.7"}
    hdrs.update(headers or {})
    return interruptible.call(_fetch_now, url, method, data, params, hdrs, timeout, max_bytes, body)


def _fetch_now(url: str, method: str, data: dict[str, Any] | None, params: dict[str, Any] | None,
               hdrs: dict[str, str], timeout: float, max_bytes: int, body: Any = None) -> FetchResult:
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False, transport=_CheckedTransport()) as client:
            cur, hops = url, 0
            while True:
                with client.stream(method, cur, data=data, json=body, params=params, headers=hdrs) as resp:
                    loc = resp.headers.get("location")
                    if resp.status_code in (301, 302, 303, 307, 308) and loc:
                        hops += 1
                        if hops > 8:
                            raise httpx.TooManyRedirects("too many redirects", request=resp.request)
                        target = resp.url.join(loc)
                        if (target.scheme, target.host, _port(target)) != (resp.url.scheme, resp.url.host, _port(resp.url)):
                            hdrs = {k: v for k, v in hdrs.items() if k in _PLAIN_HEADERS}   # an API key stays with its own host
                        cur = str(target)
                        if resp.status_code == 303 or (resp.status_code in (301, 302) and method == "POST"):
                            method, data, body = "GET", None, None
                        params = None
                        continue
                    return _read_response(resp, max_bytes)
    except httpx.TimeoutException as e:
        raise ToolError(f"Request to {url} timed out after {timeout:.0f}s.") from e
    except httpx.TooManyRedirects as e:
        raise ToolError(f"Too many redirects fetching {url}.") from e
    except httpx.InvalidURL as e:
        raise ToolError(f"Invalid address while fetching {url}: {e}") from e
    except httpx.HTTPError as e:
        raise ToolError(f"Network error fetching {url}: {type(e).__name__}: {e}") from e


def _read_response(resp: httpx.Response, max_bytes: int) -> FetchResult:
    buf = bytearray()
    truncated = False
    deadline = time.monotonic() + MAX_DOWNLOAD_S
    for chunk in resp.iter_bytes():
        if time.monotonic() > deadline:
            raise ToolError(f"{resp.url} was still sending after {MAX_DOWNLOAD_S:.0f}s, so the download was stopped "
                            "(a very slow server, or a live stream).")
        buf.extend(chunk)
        if len(buf) > max_bytes:
            truncated = True
            del buf[max_bytes:]
            break
    ctype = resp.headers.get("content-type", "")
    encoding = resp.encoding or "utf-8"
    m = re.search(r"charset=[\"']?([\w\-]+)", ctype, re.I)
    if m:
        encoding = m.group(1)
    elif buf[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encoding = "utf-16"
    elif not buf.startswith(b"\xef\xbb\xbf"):
        named = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", bytes(buf[:4096]), re.I)     # the page names its own
        if named and not named.group(1).lower().startswith(b"utf-16"):
            encoding = named.group(1).decode("ascii")
    try:
        text = bytes(buf).decode(encoding, errors="replace")
    except LookupError:
        text = bytes(buf).decode("utf-8", errors="replace")
    return FetchResult(str(resp.url), resp.status_code, ctype, text.removeprefix("\ufeff"), truncated, bytes(buf))


_DROP_TAGS = ("script", "style", "noscript", "svg", "iframe", "template", "button", "select", "nav", "footer", "aside")


def html_to_text(html: str, base_url: str = "") -> tuple[str, str]:
    """Convert HTML into compact markdown-like text. Returns (title, text)."""
    from bs4 import BeautifulSoup, NavigableString, Tag

    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup(_DROP_TAGS):
        tag.decompose()
    articles = soup.find_all("article")
    root = soup.find("main") or (articles[0] if len(articles) == 1 else None) or soup.body or soup     # several: a list page
    if len(root.get_text(strip=True)) < 200:
        root = soup.body or soup

    out: list[str] = []

    def inline(node: Any) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        name = node.name
        if name == "br":
            return "\n"
        inner = "".join(inline(c) for c in node.children)
        if name == "a":
            href = node.get("href") or ""
            txt = " ".join(inner.split())
            if href and not href.startswith(("#", "javascript:")) and txt:
                try:
                    return f"[{txt}]({urljoin(base_url, href)})"
                except ValueError:      # a malformed link ("http://[::1") must not lose the whole page
                    return txt
            return txt
        if name == "code":
            t = inner.strip()
            return f"`{t}`" if t and "\n" not in t else inner
        if name in ("strong", "b"):
            t = inner.strip()
            return f"**{t}**" if t else ""
        if name in ("em", "i"):
            t = inner.strip()
            return f"*{t}*" if t else ""
        if name == "img":
            alt = node.get("alt") or ""
            return f"[image: {alt}]" if alt else ""
        return inner

    def block(node: Any, depth: int = 0) -> None:
        if isinstance(node, NavigableString):
            t = " ".join(str(node).split())
            if t:
                out.append(t)
            return
        if not isinstance(node, Tag):
            return
        name = node.name
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            t = " ".join(inline(node).split())
            if t:
                out.append("\n" + "#" * int(name[1]) + " " + t + "\n")
        elif name == "pre":
            code = node.get_text()
            out.append("\n```\n" + code.strip("\n") + "\n```\n")
        elif name in ("ul", "ol"):
            for i, li in enumerate(node.find_all("li", recursive=False), 1):
                bullet = "  " * depth + (f"{i}. " if name == "ol" else "- ")
                if li.find(("pre", "ul", "ol", "table")) is None:
                    t = " ".join(inline(li).split())
                    if t:
                        out.append(bullet + t)
                    continue
                at = len(out)                  # a step with a code block or a list in it keeps their lines
                parts(li, depth + 1)
                if len(out) > at:
                    out[at] = bullet + out[at].lstrip()
            if not depth:
                out.append("")
        elif name == "table":
            for tr in node.find_all("tr"):
                cells = [" ".join(inline(td).split()) for td in tr.find_all(["td", "th"])]
                if any(cells):
                    out.append("| " + " | ".join(cells) + " |")
            out.append("")
        elif name in ("p", "blockquote", "dd", "dt", "figcaption", "summary") and node.find(("pre", "ul", "ol", "table", "p")) is None:
            t = " ".join(inline(node).split())
            if t:
                out.append(("> " if name == "blockquote" else "") + t + "\n")
        elif node.find(_BLOCKS) is not None:
            parts(node, depth)
        else:
            t = " ".join(inline(node).split())
            if t:
                out.append(t)

    def parts(node: Any, depth: int) -> None:
        """The children of a container: text and links between two blocks stay one line."""
        line: list[str] = []

        def flush() -> None:
            t = " ".join("".join(line).split())
            line.clear()
            if t:
                out.append(t)

        for c in node.children:
            if isinstance(c, Tag) and (c.name in _BLOCKS or c.find(_BLOCKS) is not None):
                flush()
                block(c, depth)
            elif isinstance(c, Tag) or type(c) is NavigableString:      # not a comment
                line.append(inline(c))
        flush()

    try:
        block(root)
    except RecursionError:        # thousands of nested tags
        out = [root.get_text("\n", strip=True)]
    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return title, text


_BLOCKS = ["div", "section", "article", "main", "header", "p", "ul", "ol", "table", "pre", "blockquote",
           "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "figure", "details", "body", "li", "nav"]
