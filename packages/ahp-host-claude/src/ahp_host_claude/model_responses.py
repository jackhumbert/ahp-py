"""One-off model calls (`ext-model-responses`), answered by Claude Code's CLI.

``x-createModelResponse`` is a stateless call to a model outside any chat, and
its contract is that "the model sees only what the client sent". The Agent SDK
has no bare "call the model" entry point: its only engine is the Claude Code
CLI, an agent with its own system prompt, tools and project memory. So each
call is one SDK `query` with everything of the CLI's switched off, and the
request body the CLI then sends to the API was read back (with a local fake
Messages API, `tests/test_model_responses.py`) to see what is left.

What the model is given
-----------------------

* ``system_prompt`` is the client's system text as a plain string, which
  *replaces* Claude Code's prompt; with no system message it is ``""``, never
  the default preset.
* ``tools=[]`` (no built-in tool), ``setting_sources=[]`` (no CLAUDE.md,
  settings or skills), ``strict_mcp_config`` with one in-process MCP server
  (`client_tools.server`) holding only the request's tools, and
  ``max_turns=1``. Nothing runs a client tool: ``can_use_tool`` denies the call
  (interrupting the turn) and the call goes back to the client as a
  ``toolCall`` part. The model sees such a tool as ``mcp__client__<name>``:
  the SDK offers no way to name an MCP tool otherwise, so the prefix is the one
  change to a tool's name (`client_tools.offered` also makes an unusable name
  safe).
* ``cwd`` is an empty directory of this host's own (`WORKDIR`), because the CLI
  tells the model its working directory.

What the CLI adds that cannot be turned off (read from the recorded request,
CLI 2.1.283):

* a first ``system`` block, ``You are a Claude agent, built on Anthropic's
  Claude Agent SDK.``, ahead of the client's text (the CLI always writes it;
  the billing header block that used to come with it is switched off with
  ``CLAUDE_CODE_ATTRIBUTION_HEADER=0``);
* four ``<system-reminder>`` text blocks at the head of the first user message
  the CLI itself writes (a fresh conversation, or a replayed history's last
  user message): the environment (the working directory above, platform,
  shell, OS), the model's name and knowledge cutoff, a total-tokens line, and
  today's date. A resumed conversation's new user message (and a tool result's
  content) gets the total-tokens line appended as one more block;
* ``thinking`` (a 1024-token budget) and ``context_management`` request fields,
  and ``metadata.user_id``. Thinking is turned off for a call whose
  ``maxOutputTokens`` is not above that budget, which the API would refuse.

Nothing of the user's own Claude Code configuration (CLAUDE.md, settings,
skills, MCP servers, hooks, plugins) reaches the request: the ``tools`` field
is exactly the request's tools.

``maxOutputTokens`` is ``CLAUDE_CODE_MAX_OUTPUT_TOKENS`` for the call; the
recorded request's ``max_tokens`` carries it.

History and continuations
-------------------------

A completed response's ``continuation`` is ``claude1.<session id>.<uuid of its
last assistant entry>``. A call whose history ends in an assistant message
carrying one resumes that session (``resume``, ``resume_session_at``,
``fork_session``: the original stays as it was) and sends only the messages
after it. The cut at the assistant entry matters for a tool call: the turn was
interrupted, and the CLI's own "denied" result for it must not sit in front of
the client's real one.

Without a usable continuation (none sent, or its session is gone) and with
earlier turns, the history is written as a Claude Code transcript (the JSONL
`history.py` and the SDK's session reader know) in the working directory's
project folder and resumed with ``fork_session``; the file is deleted after.
A history this cannot express (a tool call without its result, a ``data`` part
that is not an image) is refused with ``InvalidParams``, never flattened to
text. Reasoning parts are left out of a replayed history, as the API cannot
take one without its signature.

Sessions the CLI stores for these calls live under the working directory's
project folder, whose directory is `WORKDIR_NAME` inside the state directory:
`sessions.ClaudeCodeSessions` skips it, so they are never listed as sessions.
Those older than `RETENTION` are deleted at the start of each call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from ahp_host.provider.base import ModelInfo, ModelResponseRequest, ModelResponseSink
from ahp_protocol.errors import invalid_params
from ahp_protocol.ext.model_responses import (
    AGENT_UTILITY_MODEL_META_KEY,
    ERROR_QUOTA_EXCEEDED,
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT,
    INPUT_PART_DATA,
    INPUT_PART_TEXT,
    INPUT_PART_TOOL_RESULT,
    MODEL_RESPONSES_META_KEY,
    ROLE_ASSISTANT,
    ROLE_SYSTEM,
    ROLE_USER,
    STOP_CONTENT_FILTERED,
    STOP_END_TURN,
    STOP_MAX_OUTPUT_TOKENS,
    STOP_TOOL_CALLS,
    TOOL_MODE_NONE,
    TOOL_MODE_REQUIRED,
)
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKError,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolUseBlock,
    query,
)
from claude_agent_sdk import StreamEvent as SdkStreamEvent

from ahp_host_claude import client_tools

log = logging.getLogger(__name__)

__all__ = [
    "RETENTION",
    "WORKDIR_NAME",
    "Plan",
    "advertise",
    "build_plan",
    "decode_continuation",
    "encode_continuation",
    "run",
    "utility_model_id",
    "validate",
]

#: The directory, inside the state directory, model responses run in. Its name
#: is how `sessions` recognises (and hides) the conversations stored for them.
WORKDIR_NAME: Final = "ahp-model-responses"
#: Stored conversations older than this are deleted at the start of a call.
RETENTION: Final = 24 * 3600.0
#: The thinking budget the CLI requests with; a call that may not produce more
#: than this many tokens has thinking turned off.
_THINKING_BUDGET: Final = 1024
_STATUS = re.compile(r"API Error: (\d{3})")
_CONTINUATION = re.compile(r"claude1\.([0-9a-f-]{36})\.([0-9a-f-]{36}|-)")
#: Written into a transcript's entries; the CLI does not check it.
_TRANSCRIPT_VERSION: Final = "2.1.0"

Query = Callable[..., AsyncIterator[Any]]


def encode_continuation(session_id: str, at: str | None) -> str:
    """The opaque ``continuation`` for the conversation *session_id* ending at *at*."""
    return f"claude1.{session_id}.{at or '-'}"


def decode_continuation(token: Any) -> tuple[str, str | None] | None:
    """The session and entry a continuation names; None for anything else."""
    match = _CONTINUATION.fullmatch(token) if isinstance(token, str) else None
    if match is None:
        return None
    return match.group(1), None if match.group(2) == "-" else match.group(2)


# --- discovery -------------------------------------------------------------------------


def advertise(models: Sequence[ModelInfo]) -> tuple[ModelInfo, ...]:
    """*models*, each marked as able to serve a model response (never hidden)."""
    from dataclasses import replace

    return tuple(
        model
        if MODEL_RESPONSES_META_KEY in (model.meta or {})
        else replace(model, meta={**(model.meta or {}), MODEL_RESPONSES_META_KEY: {}})
        for model in models
    )


def utility_model_id(models: Sequence[ModelInfo]) -> str | None:
    """The cheapest model to recommend for small requests: a Haiku-class one, if offered."""
    for model in models:
        resolved = (model.meta or {}).get("resolvedModel")
        names = (model.id, model.name, resolved if isinstance(resolved, str) else "")
        if any("haiku" in name.casefold() for name in names):
            return model.id
    return None


def utility_meta(models: Sequence[ModelInfo]) -> dict[str, Any]:
    """`AgentInfo._meta` for the utility model; empty when there is no Haiku-class one."""
    chosen = utility_model_id(models)
    return {AGENT_UTILITY_MODEL_META_KEY: {"id": chosen}} if chosen is not None else {}


# --- the request, as one SDK query -------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """What one call sends: the system text, the new user message, and the history behind it."""

    system: str
    #: The new user message's content blocks.
    content: list[dict[str, Any]]
    #: A stored conversation to fork, and the entry to cut it at.
    resume: str | None = None
    resume_at: str | None = None
    #: Earlier messages to replay as a transcript; empty when *resume* is set.
    history: Sequence[Mapping[str, Any]] = ()


def _parts(message: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    parts = message.get("parts")
    return [p for p in parts if isinstance(p, Mapping)] if isinstance(parts, list) else []


def _tool_result_content(content: Any) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for item in content if isinstance(content, list) else ():
        if not isinstance(item, Mapping):
            continue
        text = item.get("text") if item.get("type") == "text" else None
        blocks.append({"type": "text", "text": text if isinstance(text, str) else json.dumps(item)})
    return blocks or [{"type": "text", "text": ""}]


def _user_blocks(messages: Sequence[Mapping[str, Any]], *, vision: bool) -> list[dict[str, Any]]:
    """The content blocks of consecutive user messages; tool results first, as the API needs."""
    results: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for message in messages:
        for part in _parts(message):
            kind = part.get("kind")
            if kind == INPUT_PART_TEXT:
                text = part.get("text")
                if isinstance(text, str) and text:
                    rest.append({"type": "text", "text": text})
            elif kind == INPUT_PART_DATA:
                media = part.get("contentType")
                if not (isinstance(media, str) and media.startswith("image/")):
                    raise ValueError(f"a data part of type {media!r} cannot be passed to Claude")
                if not vision:
                    raise ValueError("this model does not accept images")
                rest.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media,
                            "data": str(part.get("data", "")),
                        },
                    }
                )
            elif kind == INPUT_PART_TOOL_RESULT:
                block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": str(part.get("toolCallId", "")),
                    "content": _tool_result_content(part.get("content")),
                }
                if part.get("isError") is True:
                    block["is_error"] = True
                results.append(block)
    return [*results, *rest]


def build_plan(
    request: ModelResponseRequest,
    *,
    vision: bool = True,
    tool_names: Mapping[str, str] | None = None,
) -> Plan:
    """The query this request comes to. Raises `ValueError` for what Claude cannot be given.

    *tool_names* maps each client tool name to the name the model sees.
    """
    system = "\n\n".join(
        str(part.get("text", ""))
        for message in request.messages
        if message.get("role") == ROLE_SYSTEM
        for part in _parts(message)
        if part.get("kind") == INPUT_PART_TEXT
    )
    conversation = [m for m in request.messages if m.get("role") != ROLE_SYSTEM]
    last_assistant = max(
        (i for i, m in enumerate(conversation) if m.get("role") == ROLE_ASSISTANT), default=-1
    )
    history, trailing = conversation[: last_assistant + 1], conversation[last_assistant + 1 :]
    if not trailing or any(m.get("role") != ROLE_USER for m in trailing):
        raise ValueError("the last message must be a user message")
    content = _user_blocks(trailing, vision=vision)
    if not content:
        raise ValueError("the last user message has no content")
    if not history:
        return Plan(system, content)
    # Validated here (not at replay) so a history Claude cannot take is refused up front.
    replayed = _transcript_messages(history, "", tool_names or {}, vision=vision)
    open_calls = {
        b["id"]
        for b in (replayed[-1]["content"] if replayed[-1]["role"] == ROLE_ASSISTANT else ())
        if b["type"] == "tool_use"
    }
    answered = {b["tool_use_id"] for b in content if b["type"] == "tool_result"}
    if open_calls - answered:
        raise ValueError("a tool call in the history has no result")
    continuation = decode_continuation(history[-1].get("continuation"))
    if continuation is not None:
        return Plan(system, content, resume=continuation[0], resume_at=continuation[1])
    return Plan(system, content, history=history)


# --- a synthetic transcript ---------------------------------------------------------------


def _assistant_blocks(message: Mapping[str, Any], tool_names: Mapping[str, str]) -> list[Any]:
    blocks: list[dict[str, Any]] = []
    for part in _parts(message):
        kind = part.get("kind")
        if kind == "markdown":
            text = part.get("content")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
        elif kind == "toolCall":
            call = part.get("toolCall")
            if not isinstance(call, Mapping):
                continue
            name = str(call.get("toolName", ""))
            blocks.append(
                {
                    "type": "tool_use",
                    "id": str(call.get("toolCallId", "")),
                    "name": f"mcp__{client_tools.SERVER}__{tool_names.get(name, name)}",
                    "input": call.get("input") if isinstance(call.get("input"), Mapping) else {},
                }
            )
    return blocks


def _transcript_messages(
    history: Sequence[Mapping[str, Any]],
    model: str,
    tool_names: Mapping[str, str],
    *,
    vision: bool,
) -> list[dict[str, Any]]:
    """The API messages of *history*: consecutive same-role messages merged, calls paired."""
    merged: list[tuple[str, list[Any]]] = []
    for message in history:
        role = message.get("role")
        if role == ROLE_USER:
            blocks: list[Any] = _user_blocks([message], vision=vision)
        elif role == ROLE_ASSISTANT:
            blocks = _assistant_blocks(message, tool_names)
        else:
            continue
        if not blocks:
            continue
        if merged and merged[-1][0] == role:
            merged[-1][1].extend(blocks)
        else:
            merged.append((str(role), blocks))
    if not merged or merged[0][0] != ROLE_USER:
        raise ValueError("a history must open with a user message")
    out: list[dict[str, Any]] = []
    for index, (role, blocks) in enumerate(merged):
        if role == ROLE_ASSISTANT:
            calls = {b["id"] for b in blocks if b["type"] == "tool_use"}
            following = merged[index + 1][1] if index + 1 < len(merged) else []
            answered = {b["tool_use_id"] for b in following if b["type"] == "tool_result"}
            # The last assistant message is answered by the new message (`build_plan`).
            if index + 1 < len(merged) and calls - answered:
                raise ValueError("a tool call in the history has no result")
        out.append(
            {
                "role": role,
                "content": blocks,
                "stop": "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn",
            }
        )
    return out


def write_transcript(
    path: Path,
    session_id: str,
    cwd: Path,
    history: Sequence[Mapping[str, Any]],
    model: str,
    tool_names: Mapping[str, str],
    *,
    vision: bool = True,
) -> None:
    """Write *history* as the Claude Code transcript *session_id* at *path*."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    parent: str | None = None
    lines: list[str] = []
    for message in _transcript_messages(history, model, tool_names, vision=vision):
        entry_id = str(uuid.uuid4())
        entry: dict[str, Any] = {
            "parentUuid": parent,
            "isSidechain": False,
            "type": message["role"],
            "uuid": entry_id,
            "timestamp": now,
            "userType": "external",
            "entrypoint": "sdk-py",
            "cwd": str(cwd),
            "sessionId": session_id,
            "version": _TRANSCRIPT_VERSION,
        }
        if message["role"] == ROLE_USER:
            entry["message"] = {"role": "user", "content": message["content"]}
        else:
            entry["message"] = {
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": message["content"],
                "stop_reason": message["stop"],
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        lines.append(json.dumps(entry))
        parent = entry_id
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _config_dir() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured) if configured else Path.home() / ".claude"


def project_dir(cwd: Path) -> Path:
    """Where the CLI stores the conversations that ran in *cwd*."""
    return _config_dir() / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd.resolve()))


def _prune(directory: Path, now: float) -> None:
    """Delete stored conversations older than `RETENTION`."""
    try:
        files = list(directory.iterdir())
    except OSError:
        return
    for path in files:
        try:
            if now - path.stat().st_mtime < RETENTION:
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        except OSError:
            log.debug("could not prune %s", path, exc_info=True)


# --- validation -----------------------------------------------------------------------------


def validate(request: ModelResponseRequest, models: Sequence[ModelInfo]) -> None:
    """Refuse, before the host accepts the call, what Claude cannot be given."""
    if request.tool_mode == TOOL_MODE_REQUIRED:
        # The SDK has no `tool_choice`, so "must call a tool" cannot be enforced.
        raise invalid_params("toolMode 'required' is not supported by this provider")
    model = next((m for m in models if m.id == request.model.get("id")), None)
    names = _tool_names(request)
    if len(names) != len(request.tools):
        raise invalid_params("tool names are empty or collide once made safe for Claude")
    try:
        build_plan(
            request, vision=model.supports_vision is not False if model else True, tool_names=names
        )
    except ValueError as error:
        raise invalid_params(str(error)) from error


def _tool_names(request: ModelResponseRequest) -> dict[str, str]:
    """Each client tool's name, to the one the model sees (without the MCP prefix)."""
    offered = client_tools.offered([{"clientId": "request", "tools": list(request.tools)}])
    return {tool.published: tool.name for tool in offered}


# --- the stream, as sink calls ---------------------------------------------------------------


def error_info(
    *, kind: str | None = None, status: int | None = None, message: str = ""
) -> dict[str, Any]:
    """An `ErrorInfo` for a failure, with the well-known ``errorType`` where one applies."""
    if status is None:
        found = _STATUS.search(message)
        status = int(found.group(1)) if found else None
    if kind == "rate_limit" or status == 429:
        error_type = ERROR_RATE_LIMITED
    elif kind == "billing_error" or status == 402:
        error_type = ERROR_QUOTA_EXCEEDED
    elif status in (408, 504):
        error_type = ERROR_TIMEOUT
    elif kind == "authentication_failed" or status in (401, 403):
        error_type = "authFailed"
    elif kind == "invalid_request" or status == 400:
        error_type = "invalidRequest"
    elif kind == "server_error" or (status is not None and status >= 500):
        error_type = "providerUnavailable"
    else:
        error_type = "providerError"
    info: dict[str, Any] = {
        "errorType": error_type,
        "message": (message or "Claude Code could not answer.")[:500],
    }
    if status is not None:
        info["errorCode"] = str(status)
    return info


_STOP: Final[Mapping[str, str]] = {
    "end_turn": STOP_END_TURN,
    "stop_sequence": STOP_END_TURN,
    "max_tokens": STOP_MAX_OUTPUT_TOKENS,
    "tool_use": STOP_TOOL_CALLS,
    "refusal": STOP_CONTENT_FILTERED,
}


def _usage(usage: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not usage:
        return None

    def count(key: str) -> int | None:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    parts = [
        count(k) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    ]
    known = [p for p in parts if p is not None]
    mapped: dict[str, Any] = {}
    if known:
        mapped["inputTokens"] = sum(known)
    if (output := count("output_tokens")) is not None:
        mapped["outputTokens"] = output
    if (cached := count("cache_read_input_tokens")) is not None:
        mapped["cacheReadTokens"] = cached
    return mapped or None


@dataclass
class _Mapper:
    """SDK messages in, sink calls out; remembers what the continuation needs."""

    sink: ModelResponseSink
    #: The model's name for a tool, to the client's.
    published: Mapping[str, str]
    parts: int = 0
    blocks: dict[int, tuple[str, str, float]] = field(default_factory=dict)
    streamed: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    session_id: str | None = None
    last_assistant: str | None = None
    error: dict[str, Any] | None = None
    usage: Mapping[str, Any] | None = None
    stop_reason: str | None = None
    done: bool = False

    def _id(self, prefix: str) -> str:
        self.parts += 1
        return f"{prefix}-{self.parts}"

    async def handle(self, message: Any) -> None:
        if isinstance(message, SdkStreamEvent):
            await self._event(message.event)
        elif isinstance(message, AssistantMessage):
            await self._assistant(message)
        elif isinstance(message, ResultMessage):
            await self._result(message)

    async def _event(self, event: Mapping[str, Any]) -> None:
        kind = event.get("type")
        index = event.get("index")
        if kind == "message_start":
            message = event.get("message")
            if isinstance(message, Mapping) and isinstance(message.get("id"), str):
                self.streamed.add(message["id"])
            self.blocks.clear()
        elif kind == "content_block_start" and isinstance(index, int):
            block = event.get("content_block")
            block_type = block.get("type") if isinstance(block, Mapping) else None
            if block_type == "text":
                part = self._id("text")
                self.blocks[index] = ("text", part, time.monotonic())
                await self.sink.part({"kind": "markdown", "id": part, "content": ""})
            elif block_type == "thinking":
                part = self._id("reasoning")
                self.blocks[index] = ("thinking", part, time.monotonic())
                await self.sink.part({"kind": "reasoning", "id": part, "content": ""})
        elif kind == "content_block_delta" and isinstance(index, int):
            delta = event.get("delta")
            known = self.blocks.get(index)
            if known is None or not isinstance(delta, Mapping):
                return
            if delta.get("type") == "text_delta" and known[0] == "text":
                await self.sink.text_delta(known[1], str(delta.get("text", "")))
            elif delta.get("type") == "thinking_delta" and known[0] == "thinking":
                await self.sink.reasoning_delta(known[1], str(delta.get("thinking", "")))
        elif kind == "content_block_stop" and isinstance(index, int):
            known = self.blocks.pop(index, None)
            if known is not None and known[0] == "thinking":
                await self.sink.reasoning_delta(
                    known[1], "", duration=int((time.monotonic() - known[2]) * 1000)
                )

    async def _assistant(self, message: AssistantMessage) -> None:
        if message.parent_tool_use_id is not None:
            return
        if message.uuid:
            self.last_assistant = message.uuid
        if message.error is not None:
            # The CLI writes the API's error as an assistant message; it is not an answer.
            text = " ".join(b.text for b in message.content if isinstance(b, TextBlock))
            self.error = error_info(kind=message.error, message=text)
            return
        if message.usage:
            self.usage = message.usage
        if message.stop_reason:
            self.stop_reason = message.stop_reason
        streamed = message.message_id in self.streamed
        for block in message.content:
            if isinstance(block, ToolUseBlock):
                await self._tool_call(block)
            elif streamed:
                continue
            elif isinstance(block, TextBlock) and block.text:
                await self.sink.part(
                    {"kind": "markdown", "id": self._id("text"), "content": block.text}
                )
            elif isinstance(block, ThinkingBlock) and block.thinking:
                await self.sink.part(
                    {"kind": "reasoning", "id": self._id("reasoning"), "content": block.thinking}
                )

    async def _tool_call(self, block: ToolUseBlock) -> None:
        if block.id in self.calls:
            return
        prefix = f"mcp__{client_tools.SERVER}__"
        name = (
            self.published.get(block.name[len(prefix) :]) if block.name.startswith(prefix) else None
        )
        if name is None:
            self.error = {
                "errorType": "invalidToolCall",
                "message": f"The model called a tool that was not offered: {block.name}",
            }
            return
        self.calls.add(block.id)
        await self.sink.part(
            {
                "kind": "toolCall",
                "toolCall": {"toolCallId": block.id, "toolName": name, "input": dict(block.input)},
            }
        )

    async def _result(self, result: ResultMessage) -> None:
        self.session_id = result.session_id
        self.done = True
        if result.usage:
            self.usage = result.usage
        # The turn is cut at a tool call (denied with an interrupt), so the CLI reports it
        # ran out of turns (`max_turns=1`): that is the expected end of a call.
        cut_at_call = bool(self.calls) and result.subtype == "error_max_turns"
        if self.error is None and result.is_error and not cut_at_call:
            self.error = error_info(status=result.api_error_status, message=result.result or "")
        if self.error is not None:
            await self.sink.fail(self.error)
            return
        reason = _STOP.get(result.stop_reason or self.stop_reason or "", STOP_END_TURN)
        if self.calls:
            reason = STOP_TOOL_CALLS
        continuation = (
            encode_continuation(result.session_id, self.last_assistant)
            if result.session_id
            else None
        )
        await self.sink.complete(reason, usage=_usage(self.usage), continuation=continuation)


# --- running one call ------------------------------------------------------------------------


async def _prompt(content: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    yield {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }


async def run(
    request: ModelResponseRequest,
    sink: ModelResponseSink,
    *,
    state_dir: Path,
    models: Sequence[ModelInfo] = (),
    query_fn: Query = query,
    clock: Callable[[], float] = time.time,
) -> None:
    """Answer one request through *sink*, as one SDK query (see the module docstring)."""
    model_id = str(request.model.get("id", ""))
    model = next((m for m in models if m.id == model_id), None)
    names = _tool_names(request)
    try:
        plan = build_plan(
            request,
            vision=model.supports_vision is not False if model else True,
            tool_names=names,
        )
    except ValueError as error:
        await sink.fail({"errorType": "invalidRequest", "message": str(error)})
        return
    workdir = state_dir / WORKDIR_NAME
    workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    store = project_dir(workdir)
    await asyncio.to_thread(_prune, store, clock())

    resume, resume_at = plan.resume, plan.resume_at
    written: Path | None = None
    if resume is not None and not (store / f"{resume}.jsonl").is_file():
        # The conversation was pruned or never kept here: replay what the client sent.
        resume, resume_at = None, None
        plan = Plan(plan.system, plan.content, history=_history_of(request))
    if plan.history:
        resume = str(uuid.uuid4())
        store.mkdir(parents=True, exist_ok=True)
        written = store / f"{resume}.jsonl"
        write_transcript(written, resume, workdir.resolve(), plan.history, model_id, names)

    offered = client_tools.offered([{"clientId": "request", "tools": list(request.tools)}])
    published = {tool.name: tool.published for tool in offered}
    servers: dict[str, Any] = {}
    if offered and request.tool_mode != TOOL_MODE_NONE:
        servers[client_tools.SERVER] = client_tools.server(offered, _never_run)

    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultDeny:
        # A client tool is never run here: its call goes back to the client.
        return PermissionResultDeny(message="The client runs this tool.", interrupt=True)

    env: dict[str, str] = {"CLAUDE_CODE_ATTRIBUTION_HEADER": "0"}
    thinking: Any = None
    if request.max_output_tokens is not None:
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(request.max_output_tokens)
        if request.max_output_tokens <= _THINKING_BUDGET:
            thinking = {"type": "disabled"}
    options = ClaudeAgentOptions(
        system_prompt=plan.system,
        tools=[],
        setting_sources=[],
        strict_mcp_config=True,
        mcp_servers=servers,
        can_use_tool=can_use_tool,
        cwd=str(workdir),
        max_turns=1,
        include_partial_messages=True,
        model=model_id,
        env=env,
        resume=resume,
        resume_session_at=resume_at,
        fork_session=resume is not None,
        thinking=thinking,
    )
    mapper = _Mapper(sink, published)
    stream = query_fn(prompt=_prompt(plan.content), options=options)
    try:
        async for message in stream:
            await mapper.handle(message)
            if mapper.done:
                break
    except ClaudeSDKError as error:
        log.warning("model response failed: %s", error)
        if not mapper.done:
            await sink.fail(error_info(message="Claude Code failed to answer."))
    finally:
        closer = getattr(stream, "aclose", None)
        if closer is not None:
            await _shielded(closer())
        if written is not None:
            written.unlink(missing_ok=True)
    if not mapper.done:
        await sink.fail(error_info(message="Claude Code ended without an answer."))


def _history_of(request: ModelResponseRequest) -> list[Mapping[str, Any]]:
    conversation = [m for m in request.messages if m.get("role") != ROLE_SYSTEM]
    last = max(i for i, m in enumerate(conversation) if m.get("role") == ROLE_ASSISTANT)
    return conversation[: last + 1]


async def _shielded(closing: Awaitable[Any]) -> None:
    """Close the stream, so its CLI process ends; a failure to is only logged."""
    try:
        await closing
    except Exception:
        log.debug("closing the model response stream failed", exc_info=True)


async def _never_run(tool: client_tools.ClientTool, arguments: dict[str, Any]) -> dict[str, Any]:
    return client_tools.error("This tool is run by the client, not here.")
