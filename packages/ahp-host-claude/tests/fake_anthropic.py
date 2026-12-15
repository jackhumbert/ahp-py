"""A local stand-in for the Anthropic Messages API, for tests that run the real Claude Code CLI.

The CLI is pointed at it with ``ANTHROPIC_BASE_URL``; every request body it
sends is recorded, and each is answered with the next scripted reply (or a
short text when the script is empty), as a server-sent event stream.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Text:
    text: str
    thinking: str | None = None
    stop_reason: str = "end_turn"


@dataclass
class ToolUse:
    call_id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)
    text: str | None = None


@dataclass
class Failure:
    status: int
    error_type: str = "invalid_request_error"
    message: str = "scripted failure"


Reply = Text | ToolUse | Failure


def _events(reply: Text | ToolUse) -> list[tuple[str, dict[str, Any]]]:
    blocks: list[dict[str, Any]] = []
    stop = "end_turn"
    if isinstance(reply, Text):
        stop = reply.stop_reason
        if reply.thinking is not None:
            blocks.append({"type": "thinking", "thinking": reply.thinking})
        blocks.append({"type": "text", "text": reply.text})
    else:
        stop = "tool_use"
        if reply.text:
            blocks.append({"type": "text", "text": reply.text})
        blocks.append(
            {"type": "tool_use", "id": reply.call_id, "name": reply.name, "input": reply.input}
        )
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_fake",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-haiku-4-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 11, "output_tokens": 1},
                },
            },
        )
    ]
    for index, block in enumerate(blocks):
        kind = block["type"]
        empty = {"type": kind, **({"text": ""} if kind == "text" else {})}
        if kind == "thinking":
            empty = {"type": "thinking", "thinking": "", "signature": ""}
        if kind == "tool_use":
            empty = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": empty},
            )
        )
        if kind == "text":
            delta = {"type": "text_delta", "text": block["text"]}
        elif kind == "thinking":
            delta = {"type": "thinking_delta", "thinking": block["thinking"]}
        else:
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events.append(
            ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
        )
        if kind == "thinking":
            events.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "signature_delta", "signature": "sig"},
                    },
                )
            )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events


class _Handler(BaseHTTPRequestHandler):
    server: FakeAnthropic

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if "/v1/messages" not in self.path or not isinstance(body, dict):
            self._json(200, {})
            return
        with self.server.lock:
            self.server.requests.append(body)
            reply = self.server.script.pop(0) if self.server.script else Text("ok")
        if isinstance(reply, Failure):
            self._json(
                reply.status,
                {"type": "error", "error": {"type": reply.error_type, "message": reply.message}},
            )
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for name, payload in _events(reply):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode())
            self.wfile.flush()

    do_GET = do_POST  # noqa: N815

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class FakeAnthropic(ThreadingHTTPServer):
    """Serves on 127.0.0.1; `requests` holds each Messages request body, in order."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[dict[str, Any]] = []
        self.script: list[Reply] = []
        self.lock = threading.Lock()
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def start(self) -> FakeAnthropic:
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
