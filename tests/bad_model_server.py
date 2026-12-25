"""A model server that misbehaves the way real ones do: every request is answered by the next function of ``plans``,
which writes raw bytes (see the helpers below). Speaks the Chat Completions and the Anthropic Messages wire."""
from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

Plan = Callable[[Any, dict[str, Any]], None]


def data(obj: Any) -> bytes:
    return b"data: " + (obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()) + b"\n\n"


def delta(finish: str | None = None, **fields: Any) -> bytes:
    return data({"id": "c", "model": "m", "choices": [{"index": 0, "delta": fields, "finish_reason": finish}]})


def call(args: Any, name: str = "Read", id: str | None = "call_1", index: int | None = 0, **more: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "function", "function": {"name": name, "arguments": args}, **more}
    if id is not None:
        out["id"] = id
    if index is not None:
        out["index"] = index
    return out


DONE = b"data: [DONE]\n\n"


def stream(*parts: bytes, cut: bool = False, wait: float = 0.0) -> Plan:
    """200 with an SSE body made of *parts*; *cut* drops the connection in the middle of the chunked body."""
    def run(h: Any, body: dict[str, Any]) -> None:
        h.send_response(200)
        h.send_header("content-type", "text/event-stream")
        h.send_header("transfer-encoding", "chunked")
        h.end_headers()
        for p in parts:
            if p:
                h.wfile.write(f"{len(p):x}\r\n".encode() + p + b"\r\n")
                h.wfile.flush()
                if wait:
                    time.sleep(wait)
        if cut:
            h.close_connection = True
            h.connection.shutdown(socket.SHUT_RDWR)
        else:
            h.wfile.write(b"0\r\n\r\n")
    return run


def text(words: str, finish: str = "stop") -> Plan:
    return stream(delta(content=words), delta(finish), DONE)


def tool(args: Any, name: str = "Read", finish: str = "tool_calls", **kw: Any) -> Plan:
    return stream(delta(tool_calls=[call(args if isinstance(args, str) else json.dumps(args), name, **kw)]), delta(finish), DONE)


def status(code: int, body: Any = None, **headers: str) -> Plan:
    def run(h: Any, _body: dict[str, Any]) -> None:
        raw = body.encode() if isinstance(body, str) else json.dumps(body if body is not None else {"error": {"message": f"error {code}", "code": code}}).encode()
        h.send_response(code)
        h.send_header("content-type", "text/html" if isinstance(body, str) else "application/json")
        h.send_header("content-length", str(len(raw)))
        for k, v in headers.items():
            h.send_header(k.replace("_", "-"), v)
        h.end_headers()
        h.wfile.write(raw)
    return run


def drop(h: Any, _body: dict[str, Any]) -> None:
    """Close the connection without an answer."""
    h.close_connection = True
    h.connection.shutdown(socket.SHUT_RDWR)


def _event(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\n".encode() + data({"type": kind, **fields})


def claude(*blocks: dict[str, Any], stop: str = "end_turn", cut_after: int | None = None) -> Plan:
    """An Anthropic answer; *cut_after* n: the connection drops after n events."""
    parts = [_event("message_start", message={"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": [],
                                              "stop_reason": None, "usage": {"input_tokens": 5, "output_tokens": 1}})]
    for i, b in enumerate(blocks):
        kind = b["type"]
        empty = {"text": {"type": "text", "text": ""}, "thinking": {"type": "thinking", "thinking": "", "signature": ""},
                 "tool_use": {**b, "input": {}}}[kind]
        parts.append(_event("content_block_start", index=i, content_block=empty))
        if kind == "text":
            parts.append(_event("content_block_delta", index=i, delta={"type": "text_delta", "text": b["text"]}))
        elif kind == "thinking":
            parts.append(_event("content_block_delta", index=i, delta={"type": "thinking_delta", "thinking": b["thinking"]}))
            parts.append(_event("content_block_delta", index=i, delta={"type": "signature_delta", "signature": b.get("signature", "sig")}))
        else:
            raw = json.dumps(b["input"])
            for piece in (raw[:len(raw) // 2], raw[len(raw) // 2:]):
                parts.append(_event("content_block_delta", index=i, delta={"type": "input_json_delta", "partial_json": piece}))
        parts.append(_event("content_block_stop", index=i))
    parts += [_event("message_delta", delta={"stop_reason": stop}, usage={"output_tokens": 3}), _event("message_stop")]
    return stream(*(parts if cut_after is None else parts[:cut_after]), cut=cut_after is not None)


class BadModel:
    """``plans[i]`` answers request i; when they run out, a plain text answer does. ``bodies`` are the requests received."""

    def __init__(self, *plans: Plan, host: str = "127.0.0.1") -> None:
        self.plans = list(plans)
        self.bodies: list[dict[str, Any]] = []
        self.times: list[float] = []
        self.connections = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                outer.connections += 1
                super().setup()

            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                n = len(outer.bodies)
                outer.bodies.append(body)
                outer.times.append(time.monotonic())
                plan = outer.plans[n] if n < len(outer.plans) else (
                    claude({"type": "text", "text": "All done."}) if self.path.endswith("/messages") else text("All done."))
                try:
                    plan(self, body)
                except OSError:
                    self.close_connection = True

        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
            daemon_threads = True

            def handle_error(self, *a: Any) -> None:
                pass

        self.server = Server((host, 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{self.port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
