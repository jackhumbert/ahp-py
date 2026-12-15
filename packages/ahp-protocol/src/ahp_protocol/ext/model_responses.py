"""Model responses: one-off, stateless model calls outside any chat (``ext-model-responses``).

Unlike its siblings in this package this is **upstream's own** repo-hosted extension
(``types/extensions/ext-model-responses`` in microsoft/agent-host-protocol, specified in
``docs/specification/extensions.md``), not an ahp-py one. It stays out of the JSON Schemas and
the generated tables, so it is ported by hand from the vendored sources under
``vendor/upstream/ts/extensions/ext-model-responses/``.

A client sends :data:`CREATE_MODEL_RESPONSE_METHOD` with a client-chosen
``x-model-response:`` channel URI, subscribes to it and reduces the host's actions with
:func:`model_response_reducer`; unsubscribing cancels the response. A host that does not
implement the extension answers the method ``MethodNotFound`` (-32601). The ``x-`` action
types are not in the core version registry and must not be filtered by negotiated version.

The reducer is deliberately **not** in :data:`ahp_protocol.reducers.REDUCERS`: that table is
keyed by the corpus's reducer names and a peer never routes a reducer by URI scheme. A peer
binds this one to the channel it created.

Everything here is pure and stdlib-only; nothing raises on peer data except where noted.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Final, NotRequired, TypedDict

from ahp_protocol.reducers.js import UNDEFINED, assign, get, strict_equal
from ahp_protocol.types.protocol import ReasoningResponsePart

__all__ = [
    "AGENT_UTILITY_MODEL_META_KEY",
    "ALL_ACTION_TYPES",
    "CREATE_MODEL_RESPONSE_METHOD",
    "ERROR_INVALID_TOOL_CALL",
    "ERROR_QUOTA_EXCEEDED",
    "ERROR_RATE_LIMITED",
    "ERROR_TIMEOUT",
    "INPUT_PART_DATA",
    "INPUT_PART_TEXT",
    "INPUT_PART_TOOL_RESULT",
    "LIFECYCLE_COMPLETED",
    "LIFECYCLE_FAILED",
    "LIFECYCLE_RUNNING",
    "MODEL_IS_HIDDEN_META_KEY",
    "MODEL_RESPONSES_META_KEY",
    "MODEL_RESPONSE_CHANNEL_SCHEME",
    "REQUESTER_CLIENT",
    "REQUESTER_EXTENSION",
    "REQUESTER_MCP_SERVER",
    "ROLE_ASSISTANT",
    "ROLE_SYSTEM",
    "ROLE_USER",
    "STOP_CONTENT_FILTERED",
    "STOP_END_TURN",
    "STOP_MAX_OUTPUT_TOKENS",
    "STOP_TOOL_CALLS",
    "TOOL_MODES",
    "TOOL_MODE_AUTO",
    "TOOL_MODE_NONE",
    "TOOL_MODE_REQUIRED",
    "TYPE_DELTA",
    "TYPE_LIFECYCLE_CHANGED",
    "TYPE_PART",
    "TYPE_REASONING",
    "CreateModelResponseParams",
    "MarkdownResponsePart",
    "ModelAssistantMessage",
    "ModelDataPart",
    "ModelRequester",
    "ModelResponseState",
    "ModelSystemMessage",
    "ModelTextPart",
    "ModelToolCall",
    "ModelToolCallResponsePart",
    "ModelToolResultPart",
    "ModelUserMessage",
    "initial_model_response_state",
    "is_hidden",
    "is_model_response_uri",
    "model_response_reducer",
    "new_model_response_uri",
    "supports_model_responses",
    "utility_model",
    "validate_create_params",
]

# ─── Wire identifiers ────────────────────────────────────────────────────────

#: URI scheme of a model response channel (``x-model-response:/<uuid>``).
MODEL_RESPONSE_CHANNEL_SCHEME: Final = "x-model-response"
#: JSON-RPC command (client to host) that starts a model response.
CREATE_MODEL_RESPONSE_METHOD: Final = "x-createModelResponse"

#: ``SessionModelInfo._meta`` key; presence (value ``{}``) means the model supports the extension.
MODEL_RESPONSES_META_KEY: Final = "x-modelResponses"
#: ``SessionModelInfo._meta`` key; ``true`` advises clients to leave the model out of pickers.
MODEL_IS_HIDDEN_META_KEY: Final = "x-isHidden"
#: ``AgentInfo._meta`` key; a ``ModelSelection`` recommended for small utility requests.
AGENT_UTILITY_MODEL_META_KEY: Final = "x-utilityModel"

TYPE_PART: Final = "x-modelResponse/part"
TYPE_DELTA: Final = "x-modelResponse/delta"
TYPE_REASONING: Final = "x-modelResponse/reasoning"
TYPE_LIFECYCLE_CHANGED: Final = "x-modelResponse/lifecycleChanged"
ALL_ACTION_TYPES: Final = (TYPE_PART, TYPE_DELTA, TYPE_REASONING, TYPE_LIFECYCLE_CHANGED)

# Well-known ``ErrorInfo.errorType`` values of a failed lifecycle (hosts MAY send others).
ERROR_RATE_LIMITED: Final = "rateLimited"
ERROR_QUOTA_EXCEEDED: Final = "quotaExceeded"
ERROR_TIMEOUT: Final = "timeout"
ERROR_INVALID_TOOL_CALL: Final = "invalidToolCall"

LIFECYCLE_RUNNING: Final = "running"
LIFECYCLE_COMPLETED: Final = "completed"
LIFECYCLE_FAILED: Final = "failed"

STOP_END_TURN: Final = "endTurn"
STOP_MAX_OUTPUT_TOKENS: Final = "maxOutputTokens"
STOP_TOOL_CALLS: Final = "toolCalls"
STOP_CONTENT_FILTERED: Final = "contentFiltered"

ROLE_SYSTEM: Final = "system"
ROLE_USER: Final = "user"
ROLE_ASSISTANT: Final = "assistant"

INPUT_PART_TEXT: Final = "text"
INPUT_PART_DATA: Final = "data"
INPUT_PART_TOOL_RESULT: Final = "toolResult"

TOOL_MODE_AUTO: Final = "auto"
TOOL_MODE_REQUIRED: Final = "required"
TOOL_MODE_NONE: Final = "none"
TOOL_MODES: Final = (TOOL_MODE_AUTO, TOOL_MODE_REQUIRED, TOOL_MODE_NONE)

REQUESTER_CLIENT: Final = "client"
REQUESTER_EXTENSION: Final = "extension"
REQUESTER_MCP_SERVER: Final = "mcpServer"

_MARKDOWN: Final = "markdown"
_REASONING: Final = "reasoning"
_TOOL_CALL: Final = "toolCall"

# ─── Types ───────────────────────────────────────────────────────────────────
#
# TypedDicts over the wire shape, as in ``types.protocol``. ``ReasoningResponsePart`` is reused;
# the core package has no TypedDict for the others (the chat reducer works on mappings), so the
# ones this extension needs are declared here. ``ToolDefinition``, ``ErrorInfo``, ``UsageInfo``
# and ``ModelSelection`` stay plain ``dict[str, Any]``, as they are everywhere else in this package.


class MarkdownResponsePart(TypedDict):
    kind: str  # "markdown"
    id: str
    content: str


class ModelToolCall(TypedDict):
    toolCallId: str
    toolName: str
    #: A JSON object matching the tool's ``inputSchema``.
    input: dict[str, Any]


class ModelToolCallResponsePart(TypedDict):
    kind: str  # "toolCall"
    toolCall: ModelToolCall


class ModelTextPart(TypedDict):
    kind: str  # "text"
    text: str


class ModelDataPart(TypedDict):
    kind: str  # "data"
    #: Base64.
    data: str
    contentType: str


class ModelToolResultPart(TypedDict):
    kind: str  # "toolResult"
    toolCallId: str
    #: Text or embedded-resource tool result content.
    content: list[dict[str, Any]]
    isError: NotRequired[bool]


class ModelSystemMessage(TypedDict):
    role: str  # "system"
    parts: list[ModelTextPart]


class ModelUserMessage(TypedDict):
    role: str  # "user"
    parts: list[dict[str, Any]]


class ModelAssistantMessage(TypedDict):
    role: str  # "assistant"
    parts: list[MarkdownResponsePart | ReasoningResponsePart | ModelToolCallResponsePart]
    #: The completed response's ``continuation``. Opaque.
    continuation: NotRequired[str]


class ModelRequester(TypedDict):
    kind: str  # "client" | "extension" | "mcpServer"
    id: str
    displayName: NotRequired[str]


class CreateModelResponseParams(TypedDict):
    channel: str
    provider: str
    model: dict[str, Any]
    messages: list[dict[str, Any]]
    tools: NotRequired[list[dict[str, Any]]]
    toolMode: NotRequired[str]
    maxOutputTokens: NotRequired[int]
    requester: NotRequired[ModelRequester]
    _meta: NotRequired[dict[str, Any]]


class ModelResponseState(TypedDict):
    parts: list[dict[str, Any]]
    #: ``{status: "running"}``, ``{status: "completed", reason, usage?, continuation?}`` or
    #: ``{status: "failed", error}``.
    lifecycle: dict[str, Any]


# ─── Helpers ─────────────────────────────────────────────────────────────────


def new_model_response_uri() -> str:
    """A fresh ``x-model-response:/<uuid>`` channel URI."""
    return f"{MODEL_RESPONSE_CHANNEL_SCHEME}:/{uuid.uuid4()}"


def is_model_response_uri(uri: Any) -> bool:
    """True for a string in the model-response channel scheme (``x-model-response:...``)."""
    return isinstance(uri, str) and uri.startswith(MODEL_RESPONSE_CHANNEL_SCHEME + ":")


def _meta(info: Any) -> Mapping[str, Any]:
    meta = info.get("_meta") if isinstance(info, Mapping) else None
    return meta if isinstance(meta, Mapping) else {}


def supports_model_responses(model_info: Any) -> bool:
    """True when ``_meta['x-modelResponses']`` of a model is present (not ``null``)."""
    return _meta(model_info).get(MODEL_RESPONSES_META_KEY) is not None


def is_hidden(model_info: Any) -> bool:
    """True only when ``SessionModelInfo._meta['x-isHidden']`` is ``true``."""
    return _meta(model_info).get(MODEL_IS_HIDDEN_META_KEY) is True


def utility_model(agent_info: Any) -> dict[str, Any] | None:
    """``AgentInfo._meta['x-utilityModel']`` if it is a ``ModelSelection``."""
    value = _meta(agent_info).get(AGENT_UTILITY_MODEL_META_KEY)
    if isinstance(value, dict) and isinstance(value.get("id"), str):
        return value
    return None


# ─── Reducer ─────────────────────────────────────────────────────────────────


def initial_model_response_state() -> ModelResponseState:
    """A new response: no parts, ``running``."""
    return {"parts": [], "lifecycle": {"status": LIFECYCLE_RUNNING}}


def _is_final(state: Mapping[str, Any]) -> bool:
    lifecycle = get(state, "lifecycle")
    status = get(lifecycle, "status")
    return status in (LIFECYCLE_COMPLETED, LIFECYCLE_FAILED)


def _update_part(
    state: Mapping[str, Any], kind: str, part_id: Any, updater: Any
) -> Mapping[str, Any]:
    """Apply *updater* to the first part of *kind* with ``id === part_id``; else return *state*."""
    if _is_final(state):
        return state
    parts = get(state, "parts")
    if not isinstance(parts, list):
        return state
    for target in parts:
        if get(target, "kind") == kind and strict_equal(get(target, "id"), part_id):
            new_parts = [updater(target) if part is target else part for part in parts]
            return {**state, "parts": new_parts}
    return state


def _concat(left: Any, right: Any) -> Any:
    # JS ``+``: two strings concatenate; anything else is the peer's malformed data, kept as str.
    def text(value: Any) -> Any:
        return "undefined" if value is UNDEFINED else value

    return f"{text(left)}{text(right)}"


def model_response_reducer(state: Mapping[str, Any], action: Mapping[str, Any]) -> Any:
    """Pure reducer for ``x-model-response:`` channel state, ported from upstream's ``reducer.ts``.

    Never mutates its input. Returns *state* itself (identity) when the action changes nothing:
    an unknown action type, a part/delta/reasoning action once the lifecycle is final, or a
    delta/reasoning whose ``partId`` names no part of the right kind. A lifecycle change always
    applies, as upstream's does; the host simply dispatches nothing after a final one.
    """
    action_type = get(action, "type")

    if action_type == TYPE_PART:
        if _is_final(state):
            return state
        parts = get(state, "parts")
        part = get(action, "part")
        return {**state, "parts": [*(parts if isinstance(parts, list) else []), part]}

    if action_type == TYPE_DELTA:
        content = get(action, "content")
        return _update_part(
            state,
            _MARKDOWN,
            get(action, "partId"),
            lambda part: assign({**part}, "content", _concat(get(part, "content"), content)),
        )

    if action_type == TYPE_REASONING:
        started_at = get(action, "startedAt")
        duration = get(action, "duration")
        content = get(action, "content")

        def _reason(part: Mapping[str, Any]) -> dict[str, Any]:
            updated = assign({**part}, "content", _concat(get(part, "content"), content))
            if started_at is not UNDEFINED:
                assign(updated, "startedAt", started_at)
            if duration is not UNDEFINED:
                assign(updated, "duration", duration)
            return updated

        return _update_part(state, _REASONING, get(action, "partId"), _reason)

    if action_type == TYPE_LIFECYCLE_CHANGED:
        return assign({**state}, "lifecycle", get(action, "lifecycle"))

    return state


# ─── Request validation ──────────────────────────────────────────────────────


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def validate_create_params(params: Any) -> list[str]:
    """Problems with an ``x-createModelResponse`` request; an empty list means valid.

    A host that finds any fails the command with ``InvalidParams`` (the messages are for that
    error's text). Checked: ``messages`` non-empty, ``system`` messages only first, the last
    message a ``user`` message, every message has at least one part, a ``toolResult`` part only
    answers a tool call from the assistant message immediately before its user message, each
    tool call answered exactly once, ``toolMode`` in :data:`TOOL_MODES`, ``toolMode`` ``required``
    needs a tool, and ``maxOutputTokens`` a positive integer when present.
    """
    if not isinstance(params, Mapping):
        return ["params must be an object"]
    problems: list[str] = []
    for key in ("channel", "provider"):
        if not isinstance(params.get(key), str) or not params.get(key):
            problems.append(f"{key} must be a non-empty string")
    if not isinstance(params.get("model"), Mapping) or not isinstance(
        params["model"].get("id"), str
    ):
        problems.append("model must be an object with a string id")

    messages = params.get("messages")
    if not isinstance(messages, list) or not messages:
        problems.append("messages must be a non-empty array")
    else:
        problems.extend(_validate_messages(messages))

    tools = params.get("tools")
    if "toolMode" in params:
        mode = params["toolMode"]
        if mode not in TOOL_MODES:
            problems.append(f"toolMode must be one of {', '.join(TOOL_MODES)}")
        elif mode == TOOL_MODE_REQUIRED and not (isinstance(tools, list) and tools):
            problems.append("toolMode 'required' needs at least one tool")
    if "maxOutputTokens" in params and not _is_positive_int(params["maxOutputTokens"]):
        problems.append("maxOutputTokens must be a positive integer")
    return problems


def _validate_messages(messages: list[Any]) -> list[str]:
    problems: list[str] = []
    seen_non_system = False
    #: tool call ids the immediately preceding assistant message made, not yet answered.
    open_calls: set[str] = set()
    previous_role: Any = None
    for index, message in enumerate(messages):
        where = f"messages[{index}]"
        if not isinstance(message, Mapping):
            problems.append(f"{where} must be an object")
            previous_role = None
            continue
        role = message.get("role")
        parts = message.get("parts")
        if role not in (ROLE_SYSTEM, ROLE_USER, ROLE_ASSISTANT):
            problems.append(f"{where}.role must be system, user or assistant")
        if not isinstance(parts, list) or not parts:
            problems.append(f"{where} must have at least one part")
            parts = []
        if role == ROLE_SYSTEM and seen_non_system:
            problems.append(f"{where}: system messages must come before every other message")
        if role != ROLE_SYSTEM:
            seen_non_system = True

        if role == ROLE_USER:
            answered: set[str] = set()
            for part_index, part in enumerate(parts):
                if isinstance(part, Mapping) and part.get("kind") == INPUT_PART_TOOL_RESULT:
                    call_id = part.get("toolCallId")
                    if previous_role != ROLE_ASSISTANT or call_id not in open_calls:
                        problems.append(
                            f"{where}.parts[{part_index}]: toolResult answers no tool call "
                            "from the assistant message before it"
                        )
                    elif call_id in answered:
                        problems.append(
                            f"{where}.parts[{part_index}]: tool call {call_id!r} is answered twice"
                        )
                    else:
                        answered.add(call_id)
            if previous_role == ROLE_ASSISTANT and open_calls - answered:
                missing = ", ".join(sorted(open_calls - answered))
                problems.append(f"{where}: no toolResult for tool call(s) {missing}")
            open_calls = set()
        elif role == ROLE_ASSISTANT:
            if open_calls:
                missing = ", ".join(sorted(open_calls))
                problems.append(f"{where}: no toolResult for tool call(s) {missing} before it")
            open_calls = {
                part["toolCall"]["toolCallId"]
                for part in parts
                if isinstance(part, Mapping)
                and part.get("kind") == _TOOL_CALL
                and isinstance(part.get("toolCall"), Mapping)
                and isinstance(part["toolCall"].get("toolCallId"), str)
            }
        else:
            if open_calls:
                missing = ", ".join(sorted(open_calls))
                problems.append(f"{where}: no toolResult for tool call(s) {missing} before it")
            open_calls = set()
        previous_role = role

    last = messages[-1]
    if not (isinstance(last, Mapping) and last.get("role") == ROLE_USER):
        problems.append("the last message must be a user message")
    return problems
