"""Protocol types: ``TypedDict`` views plus the ``Spec`` registry that validates them.

The ``TypedDict``s give ``mypy --strict`` coverage over plain dicts (ADR 0001);
the ``Spec``s are the runtime half, applied where the protocol says a host MUST
validate. Both are hand-written from the vendored TypeScript source of truth
(``vendor/upstream/ts``), never from the published JSON Schemas -- those are a
derived artifact and have shipped a malformed ``$ref`` since ``spec/v0.5.0``
(``docs/research.md`` §5).

Scope: the types reachable from the round-trip corpus and the v0.1 command set.
Channel state and the full action union arrive with the reducers.
"""

from __future__ import annotations

from typing import Any, Final, NotRequired, TypedDict

from ahp_protocol.types.spec import (
    Field,
    ObjectSpec,
    ScalarSpec,
    Spec,
    UnionSpec,
    any_value,
    array_of,
    is_bool,
    is_int,
    is_number,
    is_object,
    is_string,
    one_of,
    ref,
)

__all__ = [
    "SPECS",
    "URI",
    "ActionEnvelope",
    "ActionOrigin",
    "AuthenticateParams",
    "AuthenticateTarget",
    "ChatConfigState",
    "ChatMovedAction",
    "ChatReasoningAction",
    "ChatState",
    "ChatSummary",
    "CreateChatParams",
    "Implementation",
    "InitializeResult",
    "McpServerAuthenticateTarget",
    "MultipleChatProvidersCapability",
    "ReasoningResponsePart",
    "Repository",
    "SessionChatSummary",
    "SessionStatus",
    "SessionSummary",
    "Snapshot",
    "StateAction",
    "ToolCallResult",
    "session_status_flags",
]

URI = str

ROOT_CHANNEL: Final = "ahp-root://"


# ─── SessionStatus ───────────────────────────────────────────────────────────
#
# A BITSET, not an enum. Upstream's own state.schema.json publishes it as
# `enum: [1,2,8,24,32,64]`, which rejects six of the eight status values in its
# own fixture corpora -- one of the reasons we do not generate from the schemas.
#
# JavaScript coerces bitwise operands to SIGNED int32, while the Go, Rust,
# Kotlin and Swift clients all use UNSIGNED 32-bit. For a status with bit 31 set
# the bits agree but the emitted number's sign does not. We mask to u32, which
# agrees with four of the five runtime clients; see docs/research.md §2f.


class SessionStatus:
    """Named bits, from ``types/channels-session/state.ts``.

    Values outside this set are legal and must round-trip. Note ``INPUT_NEEDED``
    is a *combination* -- ``(1 << 3) | (1 << 4)`` -- so it shares a bit with
    ``IN_PROGRESS``; a turn awaiting input is still in progress. Test against
    these with bitwise checks, never equality.
    """

    IDLE: Final = 1  # 1 << 0
    ERROR: Final = 2  # 1 << 1
    IN_PROGRESS: Final = 8  # 1 << 3
    INPUT_NEEDED: Final = 24  # (1 << 3) | (1 << 4)
    IS_READ: Final = 32  # 1 << 5
    IS_ARCHIVED: Final = 64  # 1 << 6

    #: The low five bits are the activity portion the reducers rewrite
    #: wholesale; the flags above it are sticky.
    ACTIVITY_MASK: Final = (1 << 5) - 1

    MASK: Final = 0xFFFFFFFF


def session_status_flags(status: int) -> int:
    """Normalise a status to unsigned 32-bit, preserving unknown high bits."""
    return status & SessionStatus.MASK


# ─── TypedDict views ─────────────────────────────────────────────────────────
#
# `total=False` throughout with NotRequired on the optionals, so a value read
# from the wire type-checks even when it carries keys we do not model.


class ActionOrigin(TypedDict):
    clientId: str
    clientSeq: int


class StateAction(TypedDict):
    """Open by design: every action carries `type`, the rest is variant-specific."""

    type: str


class ActionEnvelope(TypedDict):
    channel: URI
    action: StateAction
    serverSeq: int
    origin: NotRequired[ActionOrigin | None]
    rejectionReason: NotRequired[str]


class Snapshot(TypedDict):
    resource: URI
    state: dict[str, Any]
    fromSeq: int


class Implementation(TypedDict):
    name: str
    version: NotRequired[str]
    title: NotRequired[str]


class SessionSummary(TypedDict):
    resource: URI
    provider: str
    title: str
    status: int
    createdAt: str
    modifiedAt: str


class MultipleChatProvidersCapability(TypedDict, total=False):
    """Presence-only: the empty object is the capability (1.1.0)."""


class InitializeResult(TypedDict):
    protocolVersion: str
    serverSeq: int
    snapshots: list[Snapshot]
    serverInfo: NotRequired[Implementation]
    defaultDirectory: NotRequired[URI]
    completionTriggerCharacters: NotRequired[list[str]]
    terminalCommandPrefix: NotRequired[str]
    telemetry: NotRequired[dict[str, Any]]
    tcpConnections: NotRequired[dict[str, Any]]
    #: Present when chats in one session may be backed by different agents. A
    #: client MUST NOT send ``CreateChatParams.provider`` without it. Test
    #: ``is not None``, never truthiness: ``{}`` is the capability.
    multipleChatProviders: NotRequired[MultipleChatProvidersCapability]


class McpServerAuthenticateTarget(TypedDict):
    """An MCP server named by host-published session and customization state."""

    kind: str  # "mcpServer"
    session: URI
    customizationId: str


#: ``AuthenticateTargetKind`` is ``@nonexhaustive``: a value of this alias can
#: carry a ``kind`` this package has never seen, which must survive verbatim.
AuthenticateTarget = McpServerAuthenticateTarget | dict[str, Any]


class AuthenticateParams(TypedDict):
    channel: URI
    resource: str
    token: str
    expiresIn: NotRequired[int]
    scopes: NotRequired[list[str]]
    #: When present the host MUST apply the token only to that MCP server in that
    #: session (upstream `c5628cd4`).
    target: NotRequired[AuthenticateTarget]


class CreateChatParams(TypedDict):
    channel: URI
    chat: URI
    initialMessage: NotRequired[dict[str, Any]]
    source: NotRequired[dict[str, Any]]
    workingDirectories: NotRequired[list[URI]]
    title: NotRequired[str]
    #: The agent backing the new chat (1.1.0). Only with ``multipleChatProviders``.
    provider: NotRequired[str]


class ChatConfigState(TypedDict):
    """A chat's configuration. It does not inherit from the session (1.1.0)."""

    #: The chat's own ``SessionConfigSchema``; absent means the session's.
    schema: NotRequired[dict[str, Any]]
    #: Values for the ``chatMutable`` properties; a missing key takes the default.
    values: dict[str, Any]


class SessionChatSummary(TypedDict):
    """A session catalogue entry (``SessionState.chats``)."""

    resource: URI
    title: str
    origin: NotRequired[dict[str, Any]]
    interactivity: NotRequired[int | str]
    #: Reported only when it differs from the session's provider.
    provider: NotRequired[str]
    status: NotRequired[int]
    changes: NotRequired[dict[str, Any]]


class ChatSummary(TypedDict):
    resource: URI
    title: str
    status: int
    modifiedAt: str
    activity: NotRequired[str]
    changes: NotRequired[dict[str, Any]]
    origin: NotRequired[dict[str, Any]]
    movable: NotRequired[bool]
    interactivity: NotRequired[int | str]
    #: Reported only when it differs from the session's provider.
    provider: NotRequired[str]
    workingDirectories: NotRequired[list[URI]]


class ChatState(TypedDict):
    """The chat channel's state; the keys this package models, not all of them."""

    resource: URI
    title: str
    status: int
    modifiedAt: str
    turns: list[dict[str, Any]]
    activity: NotRequired[str]
    movable: NotRequired[bool]
    #: An identity field: never sent in ``session/chatUpdated``; ``chat/moved``
    #: is what changes it.
    provider: NotRequired[str]
    config: NotRequired[ChatConfigState]
    workingDirectories: NotRequired[list[URI]]
    activeTurn: NotRequired[dict[str, Any]]
    _meta: NotRequired[dict[str, Any]]


class Repository(TypedDict):
    """A Git repository a session or chat works in (1.2.0, unreleased).

    Listed in ``SessionState.repositories`` and ``ChatState.repositories``,
    each replaced whole by ``session/repositoriesChanged`` and
    ``chat/repositoriesChanged``. A client that declared
    ``ClientCapabilities.repositoryChangesets`` expands the ``{repositoryId}``
    variable of a ``branch`` or ``uncommitted`` changeset template with ``id``.
    """

    #: Opaque, host-issued, stable across restarts and worktree moves, never
    #: reused within a session. MUST NOT contain ``/``: it is spliced into a
    #: changeset URI path.
    id: str
    #: The current root (the worktree root inside a worktree). Clients MUST
    #: NOT use it as an identity -- it moves while ``id`` does not.
    root: URI


class ChatMovedAction(TypedDict):
    """Dispatched by the host on the chat channel after a cross-session move."""

    type: str  # "chat/moved"
    session: URI
    #: Absent clears the chat's ``provider``.
    provider: NotRequired[str]
    #: Absent clears ``config.schema``; with no config it creates one.
    schema: NotRequired[dict[str, Any]]


class ReasoningResponsePart(TypedDict):
    kind: str  # "reasoning"
    id: str
    content: str
    #: Producer-recorded ISO 8601 start of the reasoning interval.
    startedAt: NotRequired[str]
    #: Final elapsed ms, from the producer's clock; ``0`` is a recorded value.
    #: A client MUST NOT derive it from its own clock.
    duration: NotRequired[int]


class ChatReasoningAction(TypedDict):
    type: str  # "chat/reasoning"
    turnId: str
    partId: str
    content: str
    #: Omitted to preserve the part's existing value.
    startedAt: NotRequired[str]
    #: Omitted to preserve the part's existing value.
    duration: NotRequired[int]
    _meta: NotRequired[dict[str, Any]]


class ToolCallResult(TypedDict):
    success: bool
    pastTenseMessage: str | dict[str, Any]
    content: NotRequired[list[dict[str, Any]]]
    structuredContent: NotRequired[dict[str, Any]]
    #: Mirrors MCP ``CallToolResult._meta`` (1.1.0).
    resultMetadata: NotRequired[dict[str, Any]]
    error: NotRequired[dict[str, Any]]


# ─── Specs ───────────────────────────────────────────────────────────────────


def _is_response_id(value: Any, path: str) -> list[str]:
    """A response id is a string, a number, or null (JSON-RPC 2.0 §5)."""
    if value is None or isinstance(value, str):
        return []
    return is_int(value, path)


def _is_duration(value: Any, path: str) -> list[str]:
    """A non-negative integer number of milliseconds; ``0`` is a recorded value."""
    problems = is_int(value, path)
    if problems:
        return problems
    return [] if value >= 0 else [f"{path}: expected a non-negative duration, got {value!r}"]


def _is_non_empty_string(value: Any, path: str) -> list[str]:
    problems = is_string(value, path)
    if problems:
        return problems
    return [] if value else [f"{path}: expected a non-empty string"]


def _is_byte_count(value: Any, path: str) -> list[str]:
    """A non-negative integer (`@integer @minimum 0`), as `resourceRead` ranges are."""
    problems = is_int(value, path)
    if problems:
        return problems
    return [] if value >= 0 else [f"{path}: expected a non-negative integer, got {value!r}"]


def _is_repository_id(value: Any, path: str) -> list[str]:
    """``Repository.id``: a string that "MUST NOT contain `/`"."""
    problems = is_string(value, path)
    if problems:
        return problems
    return [] if "/" not in value else [f"{path}: a repository id must not contain '/'"]


_REPOSITORY = ObjectSpec(
    "Repository",
    (Field("id", True, _is_repository_id), Field("root", True, is_string)),
)

_POSITION = ObjectSpec(
    "Position",
    (Field("line", True, is_int), Field("character", True, is_int)),
)

_RANGE = ObjectSpec(
    "Range",
    (Field("start", True, ref("Position")), Field("end", True, ref("Position"))),
)

_ACTION_ORIGIN = ObjectSpec(
    "ActionOrigin",
    (Field("clientId", True, is_string), Field("clientSeq", True, is_int)),
)

#: Every action carries `type`; payloads are variant-specific and open. The
#: reducers -- not this spec -- know the per-action shapes.
_STATE_ACTION = ObjectSpec("StateAction", (Field("type", True, is_string),))

_ACTION_ENVELOPE = ObjectSpec(
    "ActionEnvelope",
    (
        Field("channel", True, is_string),
        Field("action", True, ref("StateAction")),
        # `serverSeq` routinely exceeds int32: fixture 016 carries 2148131814.
        Field("serverSeq", True, is_int),
        Field("origin", False, ref("ActionOrigin")),
        Field("rejectionReason", False, is_string),
    ),
)

_SNAPSHOT = ObjectSpec(
    "Snapshot",
    (
        Field("resource", True, is_string),
        Field("state", True, is_object),
        Field("fromSeq", True, is_int),
    ),
)

_IMPLEMENTATION = ObjectSpec(
    "Implementation",
    (
        Field("name", True, is_string),
        Field("version", False, is_string),
        Field("title", False, is_string),
    ),
)

_SESSION_SUMMARY_FIELDS = (
    Field("resource", True, is_string),
    Field("provider", True, is_string),
    Field("title", True, is_string),
    Field("status", True, is_int),
    Field("createdAt", True, is_string),
    Field("modifiedAt", True, is_string),
)

_SESSION_SUMMARY = ObjectSpec("SessionSummary", _SESSION_SUMMARY_FIELDS)

#: `Partial<SessionSummary>` -- identity fields are omitted by senders, and
#: fixture 020 is the fully-empty object, so nothing is required.
_PARTIAL_SESSION_SUMMARY = ObjectSpec(
    "PartialSessionSummary",
    tuple(Field(f.name, False, f.check) for f in _SESSION_SUMMARY_FIELDS),
)

_SESSION_ADDED_PARAMS = ObjectSpec(
    "SessionAddedParams",
    (Field("channel", True, is_string), Field("summary", True, ref("SessionSummary"))),
)

_INITIALIZE_RESULT = ObjectSpec(
    "InitializeResult",
    (
        Field("protocolVersion", True, is_string),
        Field("serverSeq", True, is_int),
        # MUST always be an array: MultiHostClient calls .find() on it without a
        # guard, so omitting it puts the client in an endless reconnect loop.
        Field("snapshots", True, array_of(ref("Snapshot"))),
        Field("serverInfo", False, ref("Implementation")),
        Field("defaultDirectory", False, is_string),
        Field("completionTriggerCharacters", False, array_of(is_string)),
        Field("terminalCommandPrefix", False, is_string),
        Field("telemetry", False, is_object),
        # 1.1.0, experimental: present (as `{}`) when `createTcpConnection` works.
        Field("tcpConnections", False, is_object),
        # 1.1.0: presence-only, `{}` is the capability.
        Field("multipleChatProviders", False, is_object),
        # 1.1.0: the connection's default host environment, `pathStyle` today.
        Field("environment", False, ref("HostEnvironment")),
        # 1.2.0 (unreleased), experimental: present when `createSearch` works.
        Field("search", False, is_object),
    ),
)

#: `InitializeResult.environment` (1.1.0). `pathStyle` is `posix | windows`;
#: absence means no environment metadata, never "the client's own".
_HOST_ENVIRONMENT = ObjectSpec(
    "HostEnvironment",
    (Field("pathStyle", False, is_string),),
)

#: `string | { markdown: string }`.
_STRING_OR_MARKDOWN = ScalarSpec(
    "StringOrMarkdown",
    one_of(is_string, ObjectSpec("Markdown", (Field("markdown", True, is_string),)).validate),
)

#: A bitset. Unknown bits are legal and MUST survive (fixture 005: 2147483720).
_SESSION_STATUS = ScalarSpec("SessionStatus", is_int)

_CHANGESET_OPERATION_TARGET = UnionSpec(
    "ChangesetOperationTarget",
    key="kind",
    common=(Field("kind", True, is_string),),
    variants={
        "resource": ObjectSpec(
            "Target.resource",
            (Field("resource", True, is_string), Field("nonce", False, is_string)),
        ),
        "range": ObjectSpec(
            "Target.range",
            (
                Field("resource", True, is_string),
                Field("range", True, ref("Range")),
                Field("nonce", False, is_string),
            ),
        ),
    },
)

#: The consumer of an authentication token, keyed by `kind`. Unknown kinds
#: validate as Unknown (`AuthenticateTargetKind` is `@nonexhaustive`); the host,
#: not this layer, refuses a consumer it cannot serve.
_AUTHENTICATE_TARGET = UnionSpec(
    "AuthenticateTarget",
    key="kind",
    common=(Field("kind", True, is_string),),
    variants={
        "mcpServer": ObjectSpec(
            "AuthenticateTarget.mcpServer",
            (Field("session", True, is_string), Field("customizationId", True, is_string)),
        ),
        # 1.2.0, unreleased.
        "modelSource": ObjectSpec(
            "AuthenticateTarget.modelSource",
            (Field("modelSourceId", True, is_string),),
        ),
    },
)

_AUTHENTICATE_PARAMS = ObjectSpec(
    "AuthenticateParams",
    (
        Field("channel", True, is_string),
        Field("resource", True, is_string),
        Field("token", True, is_string),
        Field("expiresIn", False, is_int),
        Field("scopes", False, array_of(is_string)),
        Field("target", False, ref("AuthenticateTarget")),
        # 1.1.0: an opaque, client-local account-selection hint (`@minLength 1`).
        Field("accountId", False, _is_non_empty_string),
        # 1.2.0, unreleased: an OIDC ID token, as much a credential as `token`
        # (`@minLength 1`).
        Field("idToken", False, _is_non_empty_string),
    ),
)

_CHAT_INPUT_QUESTION = UnionSpec(
    "ChatInputQuestion",
    key="kind",
    common=(
        Field("kind", True, is_string),
        Field("id", True, is_string),
        Field("message", True, is_string),
    ),
    variants={
        "number": ObjectSpec(
            "Question.number",
            (
                Field("min", False, is_number),
                Field("max", False, is_number),
                Field("defaultValue", False, is_number),
            ),
        ),
        "integer": ObjectSpec(
            "Question.integer",
            (
                Field("min", False, is_int),
                Field("max", False, is_int),
                Field("defaultValue", False, is_int),
            ),
        ),
    },
)

_CHAT_SOURCE = UnionSpec(
    "ChatSource",
    key="kind",
    common=(Field("kind", True, is_string),),
    variants={
        "sideChat": ObjectSpec(
            "ChatSource.sideChat",
            (Field("chat", True, is_string), Field("turnId", False, is_string)),
        ),
        "fork": ObjectSpec(
            "ChatSource.fork",
            (Field("chat", True, is_string), Field("turnId", False, is_string)),
        ),
    },
)

#: One scoped decision (0.8.0). `kind` is `global`, `workspace` or `session`;
#: only a `workspace` decision carries a `uri`.
_CUSTOMIZATION_ENABLEMENT = ObjectSpec(
    "CustomizationEnablement",
    (
        Field("kind", True, is_string),
        Field("enabled", True, is_bool),
        Field("uri", False, is_string),
    ),
)

#: Customizations are an open union keyed by `type`; fixture 003 carries an
#: unknown one that must survive verbatim.
_CUSTOMIZATION = UnionSpec(
    "Customization",
    key="type",
    common=(Field("type", True, is_string),),
    variants={
        "plugin": ObjectSpec(
            "Customization.plugin",
            (
                Field("id", True, is_string),
                Field("name", False, is_string),
                Field("uri", False, is_string),
                # Since 0.8.0 a plugin carries scoped decisions, not `enabled`.
                Field("enablement", False, array_of(_CUSTOMIZATION_ENABLEMENT.validate)),
                Field("children", False, array_of(ref("Customization"))),
            ),
        ),
        "agent": ObjectSpec(
            "Customization.agent",
            (
                Field("id", True, is_string),
                Field("name", False, is_string),
                Field("uri", False, is_string),
                Field("description", False, is_string),
                Field("model", False, is_string),
                Field("enabled", False, is_bool),
            ),
        ),
    },
)

#: JSON-RPC 2.0 framing. Classified by key presence, not by a discriminator:
#: a request has id+method, a notification method only, a response id plus
#: exactly one of result/error.
_JSON_RPC_MESSAGE = ScalarSpec(
    "JsonRpcMessage",
    one_of(
        ObjectSpec(
            "JsonRpcRequest",
            (
                Field("jsonrpc", True, is_string),
                Field("id", True, one_of(is_int, is_string)),
                Field("method", True, is_string),
                Field("params", False, any_value),
            ),
        ).validate,
        ObjectSpec(
            "JsonRpcNotification",
            (Field("jsonrpc", True, is_string), Field("method", True, is_string)),
        ).validate,
        ObjectSpec(
            "JsonRpcSuccess",
            (
                Field("jsonrpc", True, is_string),
                Field("id", True, one_of(is_int, is_string)),
                Field("result", True, any_value),
            ),
        ).validate,
        ObjectSpec(
            "JsonRpcError",
            (
                Field("jsonrpc", True, is_string),
                # A parse-error response carries a null id, per JSON-RPC 2.0.
                Field("id", True, _is_response_id),
                Field(
                    "error",
                    True,
                    ObjectSpec(
                        "ErrorObject",
                        (
                            Field("code", True, is_int),
                            Field("message", True, is_string),
                            Field("data", False, any_value),
                        ),
                    ).validate,
                ),
            ),
        ).validate,
    ),
)

_CREATE_CHAT_PARAMS = ObjectSpec(
    "CreateChatParams",
    (
        Field("channel", True, is_string),
        Field("chat", True, is_string),
        Field("initialMessage", False, is_object),
        Field("source", False, ref("ChatSource")),
        Field("workingDirectories", False, array_of(is_string)),
        # 1.1.0: a client-selected initial display title.
        Field("title", False, is_string),
        # 1.1.0: the agent backing the chat; needs `multipleChatProviders`.
        Field("provider", False, is_string),
    ),
)

_CHAT_CONFIG_STATE = ObjectSpec(
    "ChatConfigState",
    (Field("schema", False, is_object), Field("values", True, is_object)),
)

_SESSION_CHAT_SUMMARY = ObjectSpec(
    "SessionChatSummary",
    (
        Field("resource", True, is_string),
        Field("title", True, is_string),
        Field("origin", False, is_object),
        Field("interactivity", False, one_of(is_int, is_string)),
        Field("provider", False, is_string),
        Field("status", False, is_int),
        Field("changes", False, is_object),
    ),
)

_CHAT_SUMMARY = ObjectSpec(
    "ChatSummary",
    (
        Field("resource", True, is_string),
        Field("title", True, is_string),
        Field("status", True, is_int),
        Field("modifiedAt", True, is_string),
        Field("activity", False, is_string),
        Field("changes", False, is_object),
        Field("origin", False, is_object),
        Field("movable", False, is_bool),
        Field("interactivity", False, one_of(is_int, is_string)),
        Field("provider", False, is_string),
        Field("workingDirectories", False, array_of(is_string)),
    ),
)

_CHAT_MOVED_ACTION = ObjectSpec(
    "ChatMovedAction",
    (
        Field("type", True, is_string),
        Field("session", True, is_string),
        Field("provider", False, is_string),
        Field("schema", False, is_object),
    ),
)

_REASONING_RESPONSE_PART = ObjectSpec(
    "ReasoningResponsePart",
    (
        Field("kind", True, is_string),
        Field("id", True, is_string),
        Field("content", True, is_string),
        Field("startedAt", False, is_string),
        Field("duration", False, _is_duration),
    ),
)

_CHAT_REASONING_ACTION = ObjectSpec(
    "ChatReasoningAction",
    (
        Field("type", True, is_string),
        Field("turnId", True, is_string),
        Field("partId", True, is_string),
        Field("content", True, is_string),
        Field("startedAt", False, is_string),
        Field("duration", False, _is_duration),
        Field("_meta", False, is_object),
    ),
)

_TOOL_CALL_RESULT = ObjectSpec(
    "ToolCallResult",
    (
        Field("success", True, is_bool),
        Field("pastTenseMessage", True, ref("StringOrMarkdown")),
        Field("content", False, array_of(is_object)),
        Field("structuredContent", False, is_object),
        # 1.1.0: mirrors MCP `CallToolResult._meta`; arbitrary JSON inside.
        Field("resultMetadata", False, is_object),
        Field("error", False, is_object),
    ),
)

# ─── Windowed delivery (1.1.0, experimental) ──────────────────────────────────
#
# Opt-in on both sides: a `subscribe` offers `flowControl`, and a host that
# returns none has chosen ordinary delivery. Specified here so the corpus
# validates; no peer in this repository offers or accepts a window yet.

_CHANNEL_RECEIVE_LIMITS = ObjectSpec(
    "ChannelReceiveLimits",
    # `maxFrameBytes` since 1.1.0's release; `maximumFrameBytes` before it.
    (Field("windowBytes", True, is_int), Field("maxFrameBytes", True, is_int)),
)

_SUBSCRIPTION_FLOW_CONTROL_OPTIONS = ObjectSpec(
    "SubscriptionFlowControlOptions",
    (Field("receive", True, _CHANNEL_RECEIVE_LIMITS.validate),),
)

_CHANNEL_FLOW_CONTROL = ObjectSpec(
    "ChannelFlowControl",
    (
        Field("clientReceive", True, _CHANNEL_RECEIVE_LIMITS.validate),
        Field("hostReceive", True, _CHANNEL_RECEIVE_LIMITS.validate),
    ),
)

_SUBSCRIBE_PARAMS = ObjectSpec(
    "SubscribeParams",
    (
        Field("channel", True, is_string),
        Field("delivery", False, is_object),
        Field("view", False, is_object),
        Field("flowControl", False, _SUBSCRIPTION_FLOW_CONTROL_OPTIONS.validate),
    ),
)

#: With ordinary delivery `snapshot` is present (or omitted for an `EmptyState`
#: channel); with windowed delivery `flowControl` is, and `snapshot` is not.
_SUBSCRIBE_RESULT = ObjectSpec(
    "SubscribeResult",
    (
        Field("snapshot", False, ref("Snapshot")),
        Field("flowControl", False, _CHANNEL_FLOW_CONTROL.validate),
    ),
)

_RESUMED_CHANNEL_SUBSCRIPTION = ObjectSpec(
    "ResumedChannelSubscription",
    (
        Field("channel", True, is_string),
        Field("flowControl", True, _CHANNEL_FLOW_CONTROL.validate),
        # `snapshot | replay | live`, and an @exhaustive enum -- still a string.
        Field("recovery", True, is_string),
    ),
)

_CHANNEL_DELIVERY_RESUME_PARAMS = ObjectSpec(
    "ChannelDeliveryResumeParams",
    (
        Field("channel", True, is_string),
        Field("flowControl", True, _SUBSCRIPTION_FLOW_CONTROL_OPTIONS.validate),
        Field("lastAppliedServerSeq", False, is_int),
    ),
)

_RECONNECT_PARAMS = ObjectSpec(
    "ReconnectParams",
    (
        Field("channel", True, is_string),
        Field("clientId", True, is_string),
        Field("lastSeenServerSeq", True, is_int),
        Field("subscriptions", True, array_of(is_string)),
        Field(
            "windows",
            False,
            ObjectSpec(
                "ChannelDeliveryResumeOptions",
                (Field("items", True, array_of(_CHANNEL_DELIVERY_RESUME_PARAMS.validate)),),
            ).validate,
        ),
    ),
)

_RECONNECT_RESULT = UnionSpec(
    "ReconnectResult",
    key="type",
    common=(
        Field("type", True, is_string),
        Field(
            "windows",
            False,
            ObjectSpec(
                "ChannelDeliveryResumeResult",
                (Field("items", True, array_of(_RESUMED_CHANNEL_SUBSCRIPTION.validate)),),
            ).validate,
        ),
    ),
    variants={
        "replay": ObjectSpec(
            "ReconnectReplayResult",
            (
                Field("actions", True, array_of(ref("ActionEnvelope"))),
                Field("missing", True, array_of(is_string)),
            ),
        ),
        "snapshot": ObjectSpec(
            "ReconnectSnapshotResult",
            (Field("snapshots", True, array_of(ref("Snapshot"))),),
        ),
    },
)

_CHANNEL_FRAME_PARAMS = ObjectSpec(
    "ChannelFrameParams",
    (
        Field("channel", True, is_string),
        Field("data", True, is_string),
        Field("final", False, is_bool),
    ),
)

_CHANNEL_CREDIT_PARAMS = ObjectSpec(
    "ChannelCreditParams",
    # A running total that passes 2**32 on a long-lived stream (fixture 060).
    (Field("channel", True, is_string), Field("consumedBytes", True, is_int)),
)

# ─── resourceRead ──────────────────────────────────────────────────────────────

#: 1.1.0 adds an optional byte range. A receiver that does not honor it
#: ignores `position` and `length` and returns the whole resource.
_INITIALIZE_PARAMS = ObjectSpec(
    "InitializeParams",
    (
        Field("channel", True, is_string),
        Field("protocolVersions", True, array_of(is_string)),
        Field("clientId", True, is_string),
        # Presence-only members (`mcpApps`, 1.2.0's `deferredTurns` and
        # `repositoryChangesets`): an empty object is the capability, so `{}`
        # must survive.
        Field("capabilities", False, is_object),
    ),
)

#: 1.2.0, unreleased. `endTurnId` is inclusive; absent asks for `turnId` alone.
_FETCH_DEFERRED_TURNS_PARAMS = ObjectSpec(
    "FetchDeferredTurnsParams",
    (
        Field("channel", True, is_string),
        Field("turnId", True, is_string),
        Field("endTurnId", False, is_string),
    ),
)

#: 1.2.0, unreleased. Side-effect free: the host persists nothing and starts no
#: run. `automation` names the entry being edited and is absent for a new one.
#: The definition is a whole `AutomationDefinition`, checked as an object only;
#: its members are the host's to judge, which is what this command is for.
_VALIDATE_AUTOMATION_PARAMS = ObjectSpec(
    "ValidateAutomationParams",
    (
        Field("channel", True, is_string),
        Field("definition", True, is_object),
        Field("automation", False, is_string),
    ),
)

#: `severity` is `@nonexhaustive` (`error` | `warning` today), so any string
#: passes; `path` is an RFC 6901 pointer into the *returned* definition.
_AUTOMATION_PROBLEM = ObjectSpec(
    "AutomationProblem",
    (
        Field("path", False, is_string),
        Field("message", True, ref("StringOrMarkdown")),
        Field("severity", True, is_string),
    ),
)

_VALIDATE_AUTOMATION_RESULT = ObjectSpec(
    "ValidateAutomationResult",
    (
        Field("definition", True, is_object),
        Field("problems", True, array_of(ref("AutomationProblem"))),
    ),
)

_DIRECTORY_ENTRY = ObjectSpec(
    "DirectoryEntry",
    (
        Field("name", True, is_string),
        Field("type", True, is_string),
        # 1.2.0, unreleased.
        Field("isSymlink", False, is_bool),
    ),
)

_RESOURCE_LIST_RESULT = ObjectSpec(
    "ResourceListResult",
    (Field("entries", True, array_of(ref("DirectoryEntry"))),),
)

_RESOURCE_READ_PARAMS = ObjectSpec(
    "ResourceReadParams",
    (
        Field("channel", True, is_string),
        Field("uri", True, is_string),
        Field("encoding", False, is_string),
        Field("position", False, _is_byte_count),
        Field("length", False, _is_byte_count),
    ),
)

#: `size` is present if and only if the receiver honored the range; a result
#: without it is the whole resource.
_RESOURCE_READ_RESULT = ObjectSpec(
    "ResourceReadResult",
    (
        Field("data", True, is_string),
        Field("encoding", True, is_string),
        Field("contentType", False, is_string),
        Field("size", False, _is_byte_count),
    ),
)

# ─── TCP channel (1.1.0, experimental) ────────────────────────────────────────

_CREATE_TCP_CONNECTION_PARAMS = ObjectSpec(
    "CreateTcpConnectionParams",
    (
        Field("channel", True, is_string),
        Field("host", True, is_string),
        Field("port", True, is_int),
    ),
)

_TCP_DATA_PARAMS = ObjectSpec(
    "TcpDataParams",
    (Field("channel", True, is_string), Field("data", True, is_string)),
)

_TCP_EOF_PARAMS = ObjectSpec("TcpEofParams", (Field("channel", True, is_string),))

_TCP_RESET_PARAMS = ObjectSpec("TcpResetParams", (Field("channel", True, is_string),))


SPECS: Final[dict[str, Spec]] = {
    spec.name: spec
    for spec in (
        _ACTION_ENVELOPE,
        _ACTION_ORIGIN,
        _AUTHENTICATE_PARAMS,
        _AUTHENTICATE_TARGET,
        _CHANGESET_OPERATION_TARGET,
        _CHANNEL_CREDIT_PARAMS,
        _CHANNEL_FRAME_PARAMS,
        _CHAT_CONFIG_STATE,
        _CHAT_INPUT_QUESTION,
        _CHAT_MOVED_ACTION,
        _CHAT_REASONING_ACTION,
        _CHAT_SOURCE,
        _CHAT_SUMMARY,
        _CREATE_CHAT_PARAMS,
        _CREATE_TCP_CONNECTION_PARAMS,
        _CUSTOMIZATION,
        _HOST_ENVIRONMENT,
        _IMPLEMENTATION,
        _INITIALIZE_RESULT,
        _JSON_RPC_MESSAGE,
        _PARTIAL_SESSION_SUMMARY,
        _POSITION,
        _RANGE,
        _REASONING_RESPONSE_PART,
        _RECONNECT_PARAMS,
        _RECONNECT_RESULT,
        _REPOSITORY,
        _DIRECTORY_ENTRY,
        _FETCH_DEFERRED_TURNS_PARAMS,
        _VALIDATE_AUTOMATION_PARAMS,
        _AUTOMATION_PROBLEM,
        _VALIDATE_AUTOMATION_RESULT,
        _INITIALIZE_PARAMS,
        _RESOURCE_LIST_RESULT,
        _RESOURCE_READ_PARAMS,
        _RESOURCE_READ_RESULT,
        _SESSION_ADDED_PARAMS,
        _SESSION_CHAT_SUMMARY,
        _SESSION_STATUS,
        _SESSION_SUMMARY,
        _SNAPSHOT,
        _STATE_ACTION,
        _STRING_OR_MARKDOWN,
        _SUBSCRIBE_PARAMS,
        _SUBSCRIBE_RESULT,
        _TCP_DATA_PARAMS,
        _TCP_EOF_PARAMS,
        _TCP_RESET_PARAMS,
        _TOOL_CALL_RESULT,
    )
}
