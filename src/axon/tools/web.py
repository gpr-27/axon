"""
WebFetch: fetch a URL and return readable markdown-ish text (HTML), pretty JSON, or plain text.
"""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlparse

from axon.errors import ToolError
from axon.tools import _http
from axon.tools.base import Tool, ToolContext, cap_text, default_summary, int_arg, output_cap

DEFAULT_MAX_CHARS = 25_000


def _pdf_text(res: _http.FetchResult) -> str:
    from axon.tools import pdfread
    from axon.tools.fs_read import extract_pdf_text
    if res.truncated:
        raise ToolError(f"The PDF at {res.url} is larger than 5 MB, so it cannot be read here. Download it with Bash (curl -LO) and use Read.")
    with tempfile.TemporaryDirectory(prefix="axon-pdf-") as d:
        path = Path(d) / "page.pdf"
        path.write_bytes(res.raw)
        got = pdfread.extract_pages(path, 1, None)
    text = got[0] if got else extract_pdf_text(res.raw)[0]
    return text.strip() or "(The PDF has no text in it: it may be a scan. Download it with Bash (curl -LO) and use Read to see its pages.)"


class WebFetchTool(Tool):
    name: ClassVar[str] = "WebFetch"
    description: ClassVar[str] = (
        "Fetch a URL (http/https) and return its content as readable text: HTML is converted to markdown-like text "
        "(headings, lists, code blocks, links), JSON is pretty-printed, a PDF gives its text. Use for documentation pages, API references, "
        "READMEs or raw files. `prompt` states what you are looking for and is echoed with the result to focus your "
        "reading. Large pages are truncated (max_chars, default 25000); use start_char to read further. "
        "Private network addresses are refused, and servers on this computer unless the user allowed their port. "
        "No JavaScript is executed. For finding pages, use WebSearch first."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Fully-qualified http(s) URL"},
            "prompt": {"type": "string", "description": "What information you want from the page"},
            "max_chars": {"type": "integer", "minimum": 1000, "maximum": 100000, "description": "Max characters returned (default 25000)"},
            "start_char": {"type": "integer", "minimum": 0, "description": "Character offset to start from, for paging long pages"},
        },
        "required": ["url"],
        "additionalProperties": False,
    }
    # Network access with user-controlled URLs (possible data exfiltration): not read-only.
    readonly: ClassVar[bool] = False
    default_permission: ClassVar[str] = "ask"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        from axon.permissions.rules import web_address
        url = web_address(args.get("url"))
        if not url:
            raise ToolError("WebFetch requires 'url'.")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ToolError(f"Invalid URL '{url}'. Must start with http:// or https://.")
        max_chars = int_arg(args, "max_chars", DEFAULT_MAX_CHARS, lo=1000, hi=100_000)
        start = int_arg(args, "start_char", 0, lo=0)
        prompt = str(args.get("prompt") or "").strip()
        _http.ensure_online("WebFetch", url)

        res = _http.fetch(url)
        ctype = res.content_type.lower()
        if res.status >= 400:
            snippet = " ".join(res.text[:400].split())
            raise ToolError(f"HTTP {res.status} fetching {res.url}. {snippet}")

        title = ""
        if "html" in ctype or (not ctype and res.text.lstrip()[:15].lower().startswith(("<!doctype", "<html"))):
            title, body = _http.html_to_text(res.text, res.url)
        elif "json" in ctype:
            try:
                body = json.dumps(json.loads(res.text), indent=2, ensure_ascii=False)
            except ValueError:
                body = res.text
        elif "pdf" in ctype or res.raw.startswith(b"%PDF-"):
            body = _pdf_text(res)
        elif not ctype.startswith(("image/", "audio/", "video/", "font/")) and "\0" not in res.text and res.text.count("\ufffd") <= len(res.text) // 100:
            body = res.text            # YAML, TOML, scripts and feeds come with all kinds of types
        else:
            return (f"[WebFetch {res.url}: HTTP {res.status}, content-type {res.content_type or 'unknown'} is binary "
                    f"and cannot be shown as text.]")

        total = len(body)
        window = body[start : start + max_chars]
        header = [f"URL: {res.url}", f"HTTP {res.status} · {res.content_type or 'unknown type'} · {total:,} chars"]
        if window and (start or start + max_chars < total):
            header.append(f"Showing chars {start + 1:,}-{start + len(window):,} of {total:,}")
        if title:
            header.insert(1, f"Title: {title}")
        if prompt:
            header.append(f"Looking for: {prompt}")
        footer = ""
        if start + max_chars < total:
            footer = f"\n\n[... {total - start - max_chars:,} more chars. Continue with start_char={start + max_chars} ...]"
        if res.truncated:
            footer += "\n[Download stopped at the 5 MB size cap.]"
        if start and start >= total:
            window = f"(start_char={start:,} is past the end of the content, which has {total:,} chars)"
        elif not window.strip():
            window = "(no readable text content)"
        out = "\n".join(header) + "\n\n" + window + footer
        return cap_text(out, output_cap(ctx, max_chars + 2000))

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return default_summary(output, True)
        m = re.search(r"^HTTP (\d+) · (.*?) · ([\d,]+) chars", output, re.M)
        if not m:
            return default_summary(output, False)
        ctype = m.group(2).split(";")[0]
        head = output.split("\n\n", 1)[0]             # the header block: the page text below may say anything
        part = re.search(r"^Showing chars ([\d,]+-[\d,]+ of [\d,]+)$", head, re.M)
        size = f"chars {part.group(1)}" if part else f"{m.group(3)} chars"
        notes = []
        if "\n[Download stopped at the 5 MB size cap.]" in output[-400:]:
            notes.append("download stopped at 5 MB")
        if re.search(r"\[\.\.\. output truncated: [\d,]+ more characters \.\.\.\]\s*\Z", output):
            notes.append("truncated")
        return f"HTTP {m.group(1)} · {ctype} · {size}" + (f" ({', '.join(notes)})" if notes else "")
