"""The host: JSON-RPC dispatch, the command set, and the agent event mapper.

Implements the v0.1 command surface -- `initialize`, `ping`, `subscribe`,
`unsubscribe`, `listSessions`, `createSession`, `dispatchAction`, `reconnect` --
and answers `MethodNotFound` for everything else. There are no silent stubs:
because the protocol has no server capability object, that error *is* how a host
declines a feature.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import contextvars
import copy
import inspect
import json
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

from ahp_protocol import errors
from ahp_protocol.channels import AUTOMATIONS_URI, ROOT_URI, canonical_channel
from ahp_protocol.ext import is_reserved_meta_key
from ahp_protocol.ext.agent_update import AGENT_UPDATES_CAPABILITY
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    CLIENT_EXTENSIONS_CAPABILITY,
    request_params,
)
from ahp_protocol.ext.client_ext import prefixes_of as client_ext_prefixes
from ahp_protocol.ext.client_meta import AUTONOMOUS_AUTOMATIONS_META_KEY
from ahp_protocol.ext.delegation import ORIGIN_META_KEY, parse_delegation
from ahp_protocol.ext.fonts import FONTS_META_KEY, check_declaration
from ahp_protocol.ext.model_responses import (
    CREATE_MODEL_RESPONSE_METHOD,
    MODEL_RESPONSES_META_KEY,
    is_model_response_uri,
    supports_model_responses,
    validate_create_params,
)
from ahp_protocol.ext.operation import operation_params
from ahp_protocol.ext.quota import (
    QUOTA_CAPABILITY,
    QUOTA_LIST_METHOD,
    QUOTA_READ_METHOD,
)
from ahp_protocol.ext.quota import (
    source_id as quota_source_id,
)
from ahp_protocol.ext.redaction import (
    REDACTABLE_PART_KINDS,
    REDACTION_CAPABILITY,
    apply_redaction,
    find_part,
    find_turn,
    message_redacted,
    part_redacted,
)
from ahp_protocol.ext.sharing import (
    SESSION_GRANTS_METHOD,
    SESSION_SHARING_CAPABILITY,
    SHARE_SESSION_METHOD,
    grant_to_wire,
    parse_session_grants,
    parse_share_session,
)
from ahp_protocol.reducers import REDUCERS, js
from ahp_protocol.reducers.clock import now_iso
from ahp_protocol.rejections import REJECTED_BY_POLICY, TURN_STOPPING
from ahp_protocol.transport.base import Transport
from ahp_protocol.types import (
    AHP_ERROR_CODES,
    IS_CLIENT_DISPATCHABLE,
    JSON_RPC_ERROR_CODES,
)
from ahp_protocol.types.protocol import SessionStatus, session_status_flags
from ahp_protocol.versions import (
    DEFAULT_SUPPORTED_VERSIONS,
    InvalidProtocolVersionError,
    negotiate,
)

from ahp_host.core import policy as policy_mod
from ahp_host.core.audit import AuditEvent, AuditSink, emit
from ahp_host.core.auth import (
    AUTH_REQUIRED_METHOD,
    AuthRequiredReason,
    ProtectedResource,
    TokenGrant,
    TokenStore,
    auth_required,
    auth_required_params,
    scopes_satisfied,
)
from ahp_host.core.automations import (
    AUTOMATION_SCHEME,
    TERMINAL_STATUSES,
    AutomationRecord,
    AutomationStore,
    RunCredentials,
    after_date,
    after_runs,
    apply_patch,
    definition_rejection,
    disable_condition_reached,
    due_occurrences,
    iso,
    next_run_at,
    reset_cursors,
    run_count_after_update,
    target_kind,
    template_customizations,
)
from ahp_host.core.changesets import (
    CONTENT_SCHEME,
    DEFAULT_MAX_STORE_BYTES,
    Changeset,
    ContentStore,
    FileChange,
    OperationContext,
    OperationHandler,
    changes_summary,
    content_uris,
    file_entry,
)
from ahp_host.core.chat_config import (
    effective_schema,
    foreign_chat_config,
    materialise_chat_config,
    seed_chat_config,
)
from ahp_host.core.client_ext import RELAY_TIMEOUT, choose_client
from ahp_host.core.config import RootConfig, type_matches
from ahp_host.core.connection import DEFAULT_OUTBOX_LIMIT, Connection
from ahp_host.core.model_responses import ModelResponses
from ahp_host.core.outbound import OutboundRequests
from ahp_host.core.pending import PendingRequests, RequestOutcome
from ahp_host.core.plugin_copies import (
    COPY_SCHEME,
    CaptureError,
    PluginCopy,
    capture_plugin,
    copy_root,
    split_copy_uri,
)
from ahp_host.core.policies import Grantee, SharingPolicy
from ahp_host.core.policy import PRINCIPAL_METADATA_KEY, Policy, TracksChannels
from ahp_host.core.quota import Quotas
from ahp_host.core.redaction import AUDIT_KIND, RedactionError, extensions_of, redacts_live
from ahp_host.core.resources import (
    NullResourceProvider,
    RangedResourceProvider,
    ResourceContent,
    ResourceInfo,
    ResourceProvider,
    WritableResourceProvider,
    is_writable,
    path_from_file_uri,
    uri_from_path,
)
from ahp_host.core.restart import RestoredInputRequest, restored_requests, withdrawn_notice
from ahp_host.core.search import ChatDoc, Searches, SearchLimits, SearchOwner, SessionDoc
from ahp_host.core.seq import FileSequence
from ahp_host.core.sequencer import Sequencer, Subscriber
from ahp_host.core.store import InMemorySessionStore, SessionStore, StoredSession
from ahp_host.core.terminals import (
    CLAIM_GATED_ACTIONS,
    CommandFinished,
    CommandLine,
    CommandStart,
    CwdReported,
    RefusingTerminalBackend,
    ShellIntegrationParser,
    TerminalBackend,
    TerminalProcess,
    TerminalRequest,
    TerminalSessionClaim,
    claim_from_wire,
    terminal_dispatch_rejection,
    trim_scrollback,
)
from ahp_host.core.turn import (
    ActionTurnSink,
    TurnRunner,
    attached_annotations,
    attached_chats,
    tool_call_dispatch_rejection,
    user_message,
)
from ahp_host.core.watches import (
    DEFAULT_COALESCE_SECONDS,
    ResourceChange,
    ResourceWatcher,
    WatchRequest,
    new_watch_channel,
)
from ahp_host.core.wirelog import ContentMasker, WireLog
from ahp_host.provider.base import (
    AgentProvider,
    AgentSession,
    AgentSessionContext,
    ArchivesSessions,
    BackgroundsMcpServers,
    BackgroundWork,
    CancelsChats,
    Canvas,
    ChatContext,
    ClientRelayError,
    Completes,
    CompletionRequest,
    ConfigRequest,
    ConfiguresSessions,
    DeclaresCompletionTriggers,
    DescribesSession,
    DisposesSessions,
    FinishesCancelledTurns,
    FollowsActiveClients,
    FollowsChatWorkingDirectories,
    FollowsWorkingDirectories,
    ForkedFrom,
    GatesSteering,
    HandlesCustomizations,
    HostsChats,
    ManagesMcpServers,
    ModelResponseRequest,
    NoRelayClientError,
    OpensSessions,
    OriginTurn,
    ProviderChat,
    ProviderTerminal,
    ProvidesOperations,
    ReconfiguresChats,
    ReconfiguresSessions,
    ResumableAgentProvider,
    ResumesOnRestore,
    ResumesTurns,
    RetractsSteering,
    RunCredential,
    RunsModelResponses,
    SessionPublisher,
    SteersTurns,
    TransfersChats,
    TruncatesHistory,
    TurnSink,
    UpdatesAgentInfo,
    UserMessage,
    steer_takes_message_id,
)
from ahp_host.provider.quota import QuotaSource

__all__ = ["Host", "HostInfo"]

_log = logging.getLogger(__name__)


def _stored_principal(metadata: object) -> str | None:
    """The principal `_persisted_metadata` wrote, if the record has one."""
    if not isinstance(metadata, Mapping):
        return None
    value = metadata.get(PRINCIPAL_METADATA_KEY)
    return value if isinstance(value, str) and value else None


def _takes_context(handler: Any) -> bool:
    """Whether an operation handler wants the `OperationContext` as a fourth argument.

    Decided by arity so the three-argument handlers that predate the context keep
    working: `*args` or four positional parameters opt in. A signature that cannot
    be read is taken as the old shape, the one every existing handler has.
    """
    try:
        parameters = list(inspect.signature(handler).parameters.values())
    except (ValueError, TypeError):
        return False
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in parameters) or (
        sum(1 for p in parameters if p.kind in positional) >= 4
    )


#: `AutomationCapabilities.runHistoryLimit` unless the embedder says otherwise.
DEFAULT_AUTOMATION_HISTORY: Final = 20

#: Terminal runs kept on disk per automation, beyond which the oldest go -- run
#: channel, idempotency key and all. `fetchAutomationRuns` pages within this.
_RETAINED_RUNS: Final = 100
#: Client-dispatchable since 1.2.0 (unreleased), and refused by this host.
_MODEL_SOURCE_ACTIONS: Final = frozenset(
    {"root/modelSourceRegisterRequested", "root/modelSourceRemoved"}
)

#: The scheduler wakes at least this often even with nothing due, so a clock
#: that jumped (a laptop waking from sleep) is noticed within a minute.
_SCHEDULER_TICK: Final = 60.0

#: SessionStatus.Idle -- what a freshly created session reports.
_STATUS_IDLE = SessionStatus.IDLE

#: The mutable half of `SessionSummary` that `SessionState` also carries.
#: `SessionState` "inlines (denormalizes) every SessionMetadata field directly
#: onto itself", so the catalogue summary is a straight projection of the session
#: channel's own state -- which is how the host keeps the two in sync without
#: enumerating action types. `resource`, `provider` and `createdAt` are identity
#: and never appear in a change set.
#:
#: `changes` is NOT here, and that is the point: `SessionSummary` declares it,
#: `SessionState` does not. Projecting it meant writing it into the session
#: channel's state -- an undeclared key served to every later subscriber, with no
#: action to carry it to the ones already subscribed. It is held on `_Session`
#: and injected by `_project_summary` instead.
_SUMMARY_FIELDS: Final = (
    "title",
    "status",
    "activity",
    "project",
    "workingDirectories",
    "annotations",
    "_meta",
)

#: Key in `SessionSummary._meta` marking a session with no working directories.
#: A client that groups its session list by folder reads `_meta.workspaceless
#: === true` as "this chat belongs to no folder" and files it with the plain
#: chats, instead of under a folder group it cannot name. The host derives it
#: in `_project_summary`: set while the session has no working directory,
#: absent once it has one (the other `_meta` keys are kept either way).
WORKSPACELESS_META_KEY: Final = "workspaceless"

#: Upper bound on one `listSessions` page. The spec lets a server "impose its
#: own upper cap"; without one, a host with a large catalogue serialises the
#: whole thing into a single response.
_MAX_PAGE = 200

#: What a session is called before anything names it. The reference host's own
#: string, so a client that special-cases it still recognises ours.
_DEFAULT_SESSION_TITLE: Final = "New Session"

#: "Currently the standardized convention is `"!"`". Advertised in `initialize`
#: and acted on in `_start_turn` -- from the same constant, so the host cannot
#: promise a shortcut it does not honour.
TERMINAL_COMMAND_PREFIX: Final = "!"

#: What a terminal is called when `CreateTerminalParams` carried no `name`.
#: `title` is REQUIRED on both `TerminalState` and `TerminalInfo`, so there is
#: no "leave it out" option -- and the fallback is one constant because the two
#: were seeded separately: the catalogue said "Terminal" while the channel's own
#: state omitted the field entirely, so one terminal had two titles, one of them
#: schema-invalid.
_DEFAULT_TERMINAL_TITLE: Final = "Terminal"

#: And what a chat is called. The DEFAULT chat used to be given the session's
#: title instead, which is a different thing: a chat tab reading "New Session"
#: is a tab labelled with the name of the thing that contains it.
_DEFAULT_CHAT_TITLE: Final = "New Chat"

#: The mutable half of a `ChatSummary`. `resource` is identity and "MUST NOT be
#: carried in `changes`"; `origin` never changes after creation. `changes` and
#: `movable` joined in 1.0.0, and both live on `ChatState` too, so the same
#: projection keeps the catalogue entry in step with the channel.
_CHAT_SUMMARY_FIELDS: Final = (
    "title",
    "status",
    "activity",
    "modifiedAt",
    "changes",
    "movable",
    "interactivity",
    "workingDirectories",
)

#: `SessionChatSummary` (1.0.0): the compact chat catalogue a session list
#: renders from `SessionSummary.chats` without subscribing to the session.
#: Projected from each `ChatSummary`, in catalogue order.
_COMPACT_CHAT_FIELDS: Final = (
    "resource",
    "title",
    "origin",
    "provider",
    "interactivity",
    "status",
    "changes",
)

#: How long a title seeded from the first message may be. The session list is a
#: narrow column; past this it is truncated by the renderer anyway, and a title
#: cut where we can see the words is better than one cut where we cannot.
_TITLE_LIMIT: Final = 60

#: `TerminalLifecycleState` of a live terminal (0.9.0).
_TERMINAL_RUNNING: Final[Mapping[str, str]] = {"status": "running"}

#: Client-dispatchable, and between them they name the filesystem roots the
#: agent gets tool access to.
_WORKING_DIRECTORY_ACTIONS: Final = frozenset(
    {
        "session/workingDirectorySet",
        "session/workingDirectoryRemoved",
        "session/workingDirectoryReplaced",
    }
)

#: The chat-level pair (1.0.0): a chat's subset of the session's folders. Kept
#: apart from the session actions because they validate against a different
#: set -- "`directory` MUST be one of the owning session's
#: `SessionState.workingDirectories`; a host MUST reject a directory that is
#: not" -- and because nothing routed them at all: the reducer applied any
#: directory a client named, so a chat could claim a folder the session was
#: never granted.
_CHAT_WORKING_DIRECTORY_ACTIONS: Final = frozenset(
    {"chat/workingDirectorySet", "chat/workingDirectoryRemoved"}
)

#: Client actions that carry a `Message` the host accepts, and so the chat
#: attachments in it the host must resolve and pin.
_MESSAGE_ACTIONS: Final = frozenset({"chat/turnStarted", "chat/pendingMessageSet"})

#: `PendingMessageKind`. An entry with no kind is queued (1.1.0).
_PENDING_STEERING: Final = "steering"
_ALREADY_DELIVERED: Final = "that pending message was already delivered to the agent"
#: Seconds an agent has to answer `unsteer` before the removal is refused.
_UNSTEER_TIMEOUT: Final = 30.0
_PENDING_QUEUED: Final = "queued"

#: Client-dispatchable, and both name a request the host is suspended on.
#: Upstream states their rejection rules in prose ("servers SHOULD reject...")
#: and the reducers enforce none of them.
_INPUT_ACTIONS: Final = frozenset({"chat/inputAnswerChanged", "chat/inputCompleted"})

#: Client-dispatchable. The reducer moves the customization's state; only the
#: provider can move the actual server, because only the provider has one.
_MCP_LIFECYCLE_ACTIONS: Final = frozenset(
    {"session/mcpServerStartRequested", "session/mcpServerStopRequested"}
)

#: Terminal actions that change a field `TerminalInfo` also carries, so the root
#: catalogue has to be republished after them. `terminal/exited` is not here
#: because the reaper republishes on its own, and nothing else in the terminal
#: channel touches `title`, `claim` or `exitCode`.
_CATALOGUE_TERMINAL_ACTIONS: Final = frozenset({"terminal/titleChanged", "terminal/claimed"})

#: Client-dispatchable, and each resolves a tool call the host is suspended on.
#: The protocol's own validation table conditions `chat/toolCallConfirmed` on
#: the call's STATUS and never on client identity -- so any subscriber may
#: approve any other client's pending SERVER-side call. That is upstream's
#: design; the host still has to check the call is actually pending, which no
#: reducer does. `chat/toolCallComplete` is the exception and says so: "The
#: server SHOULD reject this action if the dispatching client does not match the
#: contributor's `clientId`."
_TOOL_RESOLVING_ACTIONS: Final = frozenset({"chat/toolCallConfirmed", "chat/toolCallComplete"})

#: Client-dispatchable actions whose reducers replace a tool call's `_meta` with the action's.
_TOOL_CALL_META_ACTIONS: Final = frozenset(
    {
        "chat/toolCallConfirmed",
        "chat/toolCallComplete",
        "chat/toolCallResultConfirmed",
        "chat/toolCallContentChanged",
    }
)

#: Both halves of the active-client lifecycle. `Set` expands the plugins a
#: client just published; `Removed` ends the tool calls it can no longer answer.
#: Only the first was routed, so a client that left a session politely stranded
#: every call it owned -- the exact case the disconnect path already handled.
_ACTIVE_CLIENT_ACTIONS: Final = frozenset(
    {"session/activeClientSet", "session/activeClientRemoved"}
)

#: The read half of the `resource*` family, plus the grant request. The write
#: half -- write, mkdir, copy, move, delete -- is a separate opt-in and is not
#: implemented (docs/roadmap.md section 6).
_RESOURCE_METHODS: Final = frozenset(
    {"resourceResolve", "resourceRead", "resourceList", "resourceRequest"}
)

#: The mutating half. Answered `PermissionDenied` unless the installed provider
#: is structurally a `WritableResourceProvider` -- reading discloses, writing
#: destroys, and a host must not acquire the second by installing the first.
_RESOURCE_WRITE_METHODS: Final = frozenset(
    {"resourceWrite", "resourceMkdir", "resourceDelete", "resourceMove", "resourceCopy"}
)

#: What `resourceRead` returns when the bytes are not valid UTF-8. "Binary
#: content MUST use `base64`; text content MAY use `utf-8`."
_BASE64: Final = "base64"
_UTF8: Final = "utf-8"

#: The closed `ResourceWriteMode` enum. Anything else was coerced to the
#: DEFAULT, which is the full overwrite -- the most destructive of the three
#: picked as the fallback for a value the caller got wrong.
_WRITE_MODES: Final = frozenset({"truncate", "append", "insert"})

#: The largest answer `resourceRead` will give, before base64 and JSON multiply
#: it. It bounds the bytes returned: a ranged read (`position` / `length`,
#: upstream 1.2.0) of a larger file is served when the slice fits and the
#: provider reads ranges itself. Over the bound it is a refusal, not a
#: truncation, and an embedder serving large assets raises it. 16 MiB is roughly a 21 MiB base64
#: frame; the unbounded version turned one 64 MiB file into ~970 MB of RSS.
DEFAULT_MAX_READ_BYTES: Final = 16 * 1024 * 1024

#: One server-to-client notification per OTel signal. The payload is OTLP/JSON
#: verbatim -- "AHP only adds the routing envelope" -- so this host never parses
#: or validates it, which is also why there is no OTLP encoder here.
_OTLP_METHODS: Final = {
    "logs": "otlp/exportLogs",
    "traces": "otlp/exportTraces",
    "metrics": "otlp/exportMetrics",
}


@dataclass
class _Watch:
    request: WatchRequest
    owner: Connection
    started: bool = False
    buffered: list[ResourceChange] = field(default_factory=list)
    flush: asyncio.Task[None] | None = None


def _items(wrapped: Any) -> tuple[str, ...]:
    """Unwrap the `{items: [...]}` forward-compatibility envelope."""
    if not isinstance(wrapped, Mapping):
        return ()
    items = wrapped.get("items")
    if not isinstance(items, list):
        return ()
    return tuple(i for i in items if isinstance(i, str))


def _write_mode(params: Mapping[str, Any]) -> str:
    """`ResourceWriteParams.mode`, or `InvalidParams`.

    The enum is closed -- `truncate | append | insert` -- and this coerced
    everything else, including `7`, `null` and a typo, to the DEFAULT. The
    default is the full overwrite, so the most destructive of the three modes
    was the fallback for a value the caller demonstrably got wrong, and it
    reported success. `InvalidParams`, the same answer malformed `data` gets.

    ABSENT is the only thing that means "default": invariant 18 -- an explicit
    `null` is not a missing key, and it is not a member of the enum either.
    Membership is tested behind an `isinstance` because `{} in frozenset(...)`
    raises `TypeError`, which a peer would see as `InternalError`.
    """
    if "mode" not in params:
        return "truncate"
    mode = params["mode"]
    if not isinstance(mode, str) or mode not in _WRITE_MODES:
        raise errors.invalid_params(f"mode must be one of {sorted(_WRITE_MODES)}, not {mode!r}")
    return mode


def _write_position(params: Mapping[str, Any]) -> int:
    """`ResourceWriteParams.position`, or `InvalidParams`.

    A negative offset is meaningless in all three modes and the provider had no
    reading for one: `append` computed an offset past EOF and silently NUL-padded
    the file, while `insert` and `truncate` reached `os.ftruncate` and leaked
    `[Errno 22] Invalid argument` as `InternalError` -- "the host has a bug"
    for an unambiguous caller mistake.

    The schema types it `number`, not `integer`, so `3.0` is a valid way to say
    3 and is accepted; `3.5` is not a byte offset and is refused rather than
    silently floored. `True` is rejected before either -- it is an `int` in
    Python and JSON `true` is not an offset.
    """
    position = _byte_offset(params, "position")
    return 0 if position is None else position


def _byte_offset(params: Mapping[str, Any], key: str) -> int | None:
    """A non-negative whole-number byte count at *key*, ``None`` when absent,
    or `InvalidParams`. Shared by `resourceWrite.position` and the
    `resourceRead` range, which the spec refuses the same way."""
    if key not in params:
        return None
    value = params[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise errors.invalid_params(f"{key} must be a number, not {value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        # `json.loads` accepts `Infinity` and `NaN` by default and `int()` raises
        # on both, so without this a peer picks which frames become
        # `InternalError` with a Python exception name attached.
        raise errors.invalid_params(f"{key} must be finite: {value!r}")
    if value != int(value) or value < 0:
        raise errors.invalid_params(f"{key} must be a non-negative whole number: {value!r}")
    return int(value)


def _read_range(params: Mapping[str, Any]) -> tuple[int, int | None] | None:
    """`ResourceReadParams.position` / `length` (upstream 1.2.0), or ``None``
    for a whole read. Either alone asks for a range: `position` defaults to 0
    and `length` to the rest of the resource."""
    position = _byte_offset(params, "position")
    length = _byte_offset(params, "length")
    if position is None and length is None:
        return None
    return (0 if position is None else position), length


def _slice(data: bytes, position: int, length: int | None) -> bytes:
    """The bytes a range names; empty at or past the end, as the spec says."""
    if position >= len(data):
        return b""
    return data[position:] if length is None else data[position : position + length]


def _utf8_text(data: bytes, *, cut: bool) -> str | None:
    """*data* as UTF-8, or ``None`` when it is not text.

    "A ranged result MUST NOT split a UTF-8 sequence." When the range ends
    inside the resource (*cut*), up to three trailing bytes of a sequence the
    range broke are dropped, so the result is shorter than asked -- which
    `length`, a maximum, allows -- and the next read starts on the sequence.
    A range that starts inside a sequence cannot be fixed without returning
    bytes outside it, so that one is not text and goes as `base64`.
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if not cut:
            return None
    for trim in (1, 2, 3):
        if len(data) <= trim:
            break
        try:
            return data[:-trim].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return None


def _ranged_read_result(content: Any, requested: Any, position: int, total: int) -> dict[str, Any]:
    """`ResourceReadResult` for a range this host honoured: *content* holds
    only the range's bytes, and `size` is the resource's *total*, which "MUST"
    be present exactly when the range was honoured."""
    result: dict[str, Any] = {}
    if requested != _BASE64:
        text = _utf8_text(content.data, cut=position + len(content.data) < total)
        if text is not None:
            result = {"data": text, "encoding": _UTF8}
    if not result:
        result = {"data": base64.b64encode(content.data).decode("ascii"), "encoding": _BASE64}
    if content.content_type is not None:
        result["contentType"] = content.content_type
    result["size"] = total
    return result


def _ranged_from_whole(
    content: Any, requested: Any, byte_range: tuple[int, int | None]
) -> dict[str, Any]:
    """A range served from bytes already held whole."""
    position, length = byte_range
    part = ResourceContent(
        data=_slice(content.data, position, length), content_type=content.content_type
    )
    return _ranged_read_result(part, requested, position, len(content.data))


def _read_result(content: Any, requested: Any) -> dict[str, Any]:
    """`ResourceReadResult`, honouring the requested encoding where possible.

    "The server SHOULD honor the `encoding` requested... If the server cannot
    provide the requested encoding, it MUST fall back to either `base64` or
    `utf-8`." Bytes that are not valid UTF-8 cannot be sent as `utf-8` at all,
    so that is the one case where the fallback is forced.
    """
    result: dict[str, Any] = {}
    if requested != _BASE64:
        try:
            result = {"data": content.data.decode("utf-8"), "encoding": _UTF8}
        except UnicodeDecodeError:
            result = {}
    if not result:
        result = {"data": base64.b64encode(content.data).decode("ascii"), "encoding": _BASE64}
    if content.content_type is not None:
        result["contentType"] = content.content_type
    return result


@dataclass
class _Terminal:
    channel: str
    parser: ShellIntegrationParser
    process: TerminalProcess | None = None
    #: The command line an OSC 633 `E` announced, waiting for the `C` that
    #: starts the command it describes.
    pending_command: str = ""
    command_id: str | None = None
    announced: bool = False
    #: When the running command started, for `commandFinished.durationMs`.
    started_ms: int = 0
    #: Watches the child and publishes `terminal/exited`. Held so it is not
    #: garbage-collected mid-flight.
    reaper: asyncio.Task[None] | None = None
    #: False until the channel is registered and buffered output flushed. A pty
    #: backend arms its reader in the constructor, so the child's first bytes
    #: can arrive while `_create_terminal` is still awaiting registration --
    #: they are held in `early_output` (in arrival order) instead of being fed
    #: to a parser whose publishes would land on a channel that does not exist
    #: yet and vanish.
    ready: bool = False
    early_output: list[bytes] = field(default_factory=list)

    async def close(self) -> None:
        if self.process is not None:
            with contextlib.suppress(Exception):
                await self.process.kill()
        self.parser.reset()


def _terminal_info(state: Any) -> dict[str, Any]:
    """The `TerminalInfo` fields the root catalogue carries.

    `title` and `claim` are REQUIRED alongside `resource` (schema
    `TerminalInfo.required`), and we sent neither reliably -- the catalogue
    went out as `{resource, isPty}`, where `isPty` is not even a TerminalInfo
    field. A client reading a required field that is absent has nothing to
    render the row with.
    """
    if not isinstance(state, Mapping):
        # Still valid: the caller supplies `resource`, and a title beats an
        # entry the client cannot render at all.
        return {"title": _DEFAULT_TERMINAL_TITLE, "claim": {}, "lifecycle": dict(_TERMINAL_RUNNING)}
    lifecycle = state.get("lifecycle")
    # `lifecycle` is required on `TerminalInfo` since 0.9.0 and replaces the
    # old top-level `exitCode`: an exit is `{status: "exited", exitCode?}`.
    return {
        "title": state.get("title")
        if isinstance(state.get("title"), str)
        else _DEFAULT_TERMINAL_TITLE,
        "claim": state.get("claim") or {},
        "lifecycle": dict(lifecycle if isinstance(lifecycle, Mapping) else _TERMINAL_RUNNING),
    }


#: File suffix -> customization type. The explicit convention: a file that says
#: what it is in its own name.
_CHILD_SUFFIXES: Final = {
    ".prompt.md": "prompt",
    "skill.md": "skill",
    ".agent.md": "agent",
    ".instructions.md": "rule",
    ".rule.md": "rule",
    ".hook.md": "hook",
}

#: Containing directory -> customization type, and the one a real client
#: actually uses: `.github/agents/foo.md` carries its type in the directory,
#: not the filename.
#:
#: The names are **not** the obvious ones, and guessing got two of four wrong.
#: They are what VS Code's own tests read
#: (`chat/test/browser/actions/createPluginAction.test.ts`):
#:
#:   agents/    -> agent
#:   commands/  -> prompt   NOT `prompts/`
#:   rules/     -> rule     NOT `instructions/`
#:   skills/    -> skill    a DIRECTORY per skill, holding SKILL.md
#:
#: `prompts` and `instructions` are kept as aliases because they are what a
#: reader of the spec would write, and accepting both costs nothing.
_CHILD_DIRECTORIES: Final = {
    "agents": "agent",
    "commands": "prompt",
    "prompts": "prompt",
    "rules": "rule",
    "instructions": "rule",
    "skills": "skill",
    "hooks": "hook",
}


def _child_customization(
    plugin: Mapping[str, Any], uri: str, name: str, content: bytes
) -> dict[str, Any] | None:
    """One child of a client-published plugin.

    The id is namespaced under the plugin's, because ids are "session-unique"
    and two clients may publish a plugin containing the same file name.
    """
    lowered = name.lower()
    kind = next(
        (value for suffix, value in _CHILD_SUFFIXES.items() if lowered.endswith(suffix)), None
    )
    if kind is None:
        # Fall back to the containing directory. A filename that says nothing
        # is the norm, not the exception -- and a type this host still cannot
        # work out is skipped rather than guessed, because a mislabelled child
        # renders in the wrong section and the client cannot correct that.
        parts = uri.rstrip("/").split("/")
        kind = _CHILD_DIRECTORIES.get(parts[-2].lower()) if len(parts) > 1 else None
    if kind is None:
        return None
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return None
    return {
        "type": kind,
        "id": f"{plugin.get('id')}/{name}",
        "uri": uri,
        "name": _title_of(text) or name,
        "enabled": True,
    }


#: `CustomizationEnablementKind`. Only `workspace` names a `uri`.
_ENABLEMENT_KINDS: Final = frozenset({"global", "workspace", "session"})


def _mcp_server_entry(state: Any, customization_id: Any) -> Mapping[str, Any] | None:
    """The `mcpServer` customization with *customization_id*, top level or nested.

    The same search order as the reducer's `updateMcpServerCustomization`: a
    top-level hit that is not an MCP server ends the search.
    """
    if not isinstance(state, Mapping) or not isinstance(customization_id, str):
        return None
    customizations = state.get("customizations")
    if not isinstance(customizations, list):
        return None
    for entry in customizations:
        if isinstance(entry, Mapping) and entry.get("id") == customization_id:
            return entry if entry.get("type") == "mcpServer" else None
    for container in customizations:
        children = container.get("children") if isinstance(container, Mapping) else None
        for child in children if isinstance(children, list) else ():
            if isinstance(child, Mapping) and child.get("id") == customization_id:
                return child if child.get("type") == "mcpServer" else None
    return None


def _mcp_server_state(state: Any, customization_id: Any) -> Mapping[str, Any] | None:
    entry = _mcp_server_entry(state, customization_id)
    server = entry.get("state") if entry is not None else None
    return server if isinstance(server, Mapping) else None


def _authenticate_target(raw: Any) -> tuple[str, str]:
    """`(session, customizationId)` of an `AuthenticateParams.target`, or `InvalidParams`.

    The only kind there is is `mcpServer`; `AuthenticateTargetKind` is
    `@nonexhaustive`, so a kind we do not know arrives from a newer client and
    is refused. Nothing else is safe: we cannot tell which consumer it names, so
    we cannot honour it, and falling back to an untargeted push would apply the
    token more widely than the client asked -- the leak the field exists to
    prevent.
    """
    if not isinstance(raw, Mapping):
        raise errors.invalid_params("target must be an object")
    kind = raw.get("kind")
    if not isinstance(kind, str):
        raise errors.invalid_params("target.kind is required and must be a string")
    if kind != "mcpServer":
        raise errors.invalid_params(f"unsupported authenticate target kind {kind!r}")
    session = raw.get("session")
    customization_id = raw.get("customizationId")
    if not isinstance(session, str) or not isinstance(customization_id, str):
        raise errors.invalid_params("target.session and target.customizationId are required")
    return session, customization_id


def _target_detail(raw: Any) -> dict[str, Any]:
    """What an audit record says about a target: its session and server, if it names them."""
    if not isinstance(raw, Mapping):
        return {}
    session = raw.get("session")
    customization_id = raw.get("customizationId")
    if not isinstance(session, str) or not isinstance(customization_id, str):
        return {}
    return {"target": {"session": session, "customizationId": customization_id}}


def _enablement_rejection(enablement: Any) -> str | None:
    """Why a `session/customizationToggled` decision list is unusable, if it is.

    Since 0.8.0 the action carries `enablement: CustomizationEnablement[]`
    where it used to carry `enabled: boolean`. A toggle in the old shape --
    what a client that negotiated 0.7.0 still sends -- would reduce to a no-op
    (upstream's reducer throws on it) while the client's optimistic state shows
    it applied; rejecting it tells that client to revert.
    """
    if not isinstance(enablement, list):
        return "session/customizationToggled requires an enablement array"
    for decision in enablement:
        if not isinstance(decision, Mapping):
            return "each enablement decision must be an object"
        if decision.get("kind") not in _ENABLEMENT_KINDS:
            return "enablement kind must be global, workspace or session"
        if not isinstance(decision.get("enabled"), bool):
            return "each enablement decision needs a boolean enabled"
        if decision.get("kind") == "workspace" and not isinstance(decision.get("uri"), str):
            return "a workspace enablement decision needs a uri"
    return None


def _effective_enabled(enablement: Any) -> bool:
    """``enablement?.[0]?.enabled ?? true`` -- an empty list is no decision."""
    if isinstance(enablement, list) and enablement and isinstance(enablement[0], Mapping):
        enabled = enablement[0].get("enabled")
        if isinstance(enabled, bool):
            return enabled
    return True


def _title_of(text: str) -> str | None:
    """A markdown child's display name: its front-matter `name`, or its H1.

    Read rather than invented, because the client wrote the file and the name
    in it is the one a user will recognise.
    """
    for line in text.splitlines()[:20]:
        stripped = line.strip()
        if stripped.lower().startswith("name:"):
            return stripped[5:].strip().strip("\"'") or None
        if stripped.startswith("# "):
            return stripped[2:].strip() or None
    return None


def _reducer_for_restored(uri: str, state: Mapping[str, Any], session_uri: str) -> str:
    """Which reducer a stored channel gets back.

    Chosen by SHAPE, not by URI, for the same reason the sequencer binds
    reducers at registration: session and chat URIs are client-chosen and
    opaque, so a scheme test would restore a channel with no reducer at all --
    the failure that froze state in `docs/experiments.md` E12, made permanent by
    being written to disk.
    """
    if uri == f"{session_uri}/annotations" or "annotations" in state:
        return "annotations"
    if "turns" in state:
        return "chat"
    if "claim" in state and "content" in state:
        # A provider's terminal (1.0.0 retention): `claim` is TerminalState's
        # alone, and a session never carries `content`.
        return "terminal"
    return "session"


#: `ErrorInfo.errorType` of the error part a restored, interrupted turn ends
#: with. Not a contract with clients (the schema takes any string); the host
#: reads it back to tell a turn the restart failed from one that failed on its
#: own, when deciding what to resume.
_RESTART_ERROR_TYPE: Final = "host.restart"


def _restart_error_part(*, resumable: bool) -> dict[str, Any]:
    """The error part a turn the restart failed ends with."""
    part: dict[str, Any] = {
        "kind": "error",
        "error": {
            "errorType": _RESTART_ERROR_TYPE,
            "message": "The host restarted while this turn was running.",
        },
    }
    if resumable:
        part["resumable"] = True
    return part


def _failed_by_restart(
    state: Mapping[str, Any],
    active: Any,
    *,
    resumable: bool,
    notice: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """*state* with its `activeTurn` ended as a failed turn.

    *notice* is a response part added just before the error -- the
    `systemNotification` naming the open requests the restart withdrew
    (`core/restart.py`), so the user reads why the question they were asked
    is gone where they were asked it.

    Run through the chat reducer's own `chat/error` rather than rebuilt by
    hand, so the turn has exactly the shape a live failure produces: tools
    that never finished are cancelled as skipped, the error part is last, the
    status reads as an error. Two things differ from a live failure. An
    input request nobody answered is dropped first -- nothing is left to
    answer it, and kept, it would hold the chat at "input needed" once the turn
    is reopened. And `modifiedAt` stays what was stored: the reducer would
    move it back to the turn's start plus a duration of zero, and the chat
    would drop down a list sorted by recent activity for having been restarted.
    """
    if not isinstance(active, Mapping):
        return {key: value for key, value in state.items() if key != "activeTurn"}
    parts = active.get("responseParts")
    cleaned = dict(active)
    if isinstance(parts, list):
        cleaned["responseParts"] = [
            part
            for part in parts
            if not (
                isinstance(part, Mapping)
                and part.get("kind") == "inputRequest"
                and "response" not in part
            )
        ]
    if notice is not None:
        kept = cleaned.get("responseParts")
        cleaned["responseParts"] = [*(kept if isinstance(kept, list) else []), dict(notice)]
    error_part = _restart_error_part(resumable=resumable)
    ended = REDUCERS["chat"](
        {**state, "activeTurn": cleaned},
        {"type": "chat/error", "turnId": cleaned.get("id"), "part": error_part, "duration": 0},
    )
    result = dict(ended)
    if result.get("activeTurn") is not None:
        # The reducer declined (an id it cannot match). The turn must still
        # leave `activeTurn`; losing it is the lesser evil next to a chat that
        # can never take another turn.
        result.pop("activeTurn", None)
    if "modifiedAt" in state:
        result["modifiedAt"] = state["modifiedAt"]
    return result


def _turns_with_message_origins(turns: Any) -> Any:
    """Stored turns, each message given the `origin` the schema requires.

    External turns were published without one until it was fixed, and those
    turns are on disk: a chat holding one fails to decode in every strict
    client, forever. They were typed by the user (see `external_turn`), so
    that is the origin they get back. Anything else is left as it was.
    """
    if not isinstance(turns, list):
        return turns
    repaired: list[Any] = []
    for turn in turns:
        message = turn.get("message") if isinstance(turn, Mapping) else None
        if isinstance(message, Mapping) and "origin" not in message:
            turn = {**turn, "message": {**message, "origin": {"kind": "user"}}}
        repaired.append(turn)
    return repaired


def _connection_identity(client_id: Any) -> str:
    """The id a connection is known by, minted when the client supplied none.

    The schema calls `clientId` a "Unique client identifier", and `""` is not
    one -- it is what an unset config value looks like on the wire. Kept
    verbatim it made every peer that sent it the *same* peer: `holds_claim`
    handed them each other's terminals, the active-client gate let one assert
    another's role, and the removal on disconnect skipped them all, leaving the
    session advertising tools nobody could execute.

    So an empty id is treated as the absence it is. A client cannot learn the
    minted value -- `InitializeResult` has no field for it, which was already
    true of the non-string case -- and that is why an `activeClient` claim on
    `""` is then refused by the gate in `_create_session` rather than quietly
    rewritten: the client asked to be an identity the host cannot give it.
    """
    return client_id if isinstance(client_id, str) and client_id else str(uuid.uuid4())


def _active_clients(active_client: Any) -> list[Any]:
    """`createSession.activeClient` as the initial `activeClients` list.

    `tools` is required on `SessionActiveClient` and a client that omits it is
    malformed, but the list is fanned out to every subscriber and a missing key
    would break their iteration -- so it is normalised, not rejected. Everything
    else on the entry survives verbatim (ADR 0001).
    """
    if not isinstance(active_client, Mapping):
        return []
    client_id = active_client.get("clientId")
    if not isinstance(client_id, str) or not client_id:
        # Without a clientId the entry is unaddressable: nothing can update it,
        # remove it, or be told to execute its tools. An empty one is no more
        # addressable than a missing one -- see `_connection_identity`.
        return []
    entry = dict(active_client)
    if not isinstance(entry.get("tools"), list):
        entry["tools"] = []
    return [entry]


def _pending_entries(state: Any) -> list[tuple[str, Mapping[str, Any]]]:
    """A chat's pending input as `(kind, entry)`, in the list's raw order.

    1.1.0 keeps steering and queued input in one `queuedMessages` list; an
    entry with no `kind` comes from a 1.0.0 snapshot and is queued. The
    deprecated `steeringMessage` mirror is deduplicated against the list by id
    -- "using the list entry and its kind when present" -- and only an entry
    found nowhere else, which a session saved before 1.1.0 can still hold, is
    taken from it, as steering, ahead of the list. An entry of a kind this host
    does not know is left alone rather than run as the wrong thing.
    """
    if not isinstance(state, Mapping):
        return []
    entries: list[tuple[str, Mapping[str, Any]]] = []
    listed = state.get("queuedMessages")
    for entry in listed if isinstance(listed, list) else ():
        if not isinstance(entry, Mapping):
            continue
        kind = entry.get("kind")
        kind = _PENDING_QUEUED if kind is None else kind
        if kind in (_PENDING_STEERING, _PENDING_QUEUED):
            entries.append((kind, entry))
    mirror = state.get("steeringMessage")
    if isinstance(mirror, Mapping) and not any(
        js.strict_equal(entry.get("id"), mirror.get("id"))
        for entry in (listed if isinstance(listed, list) else ())
        if isinstance(entry, Mapping)
    ):
        entries.insert(0, (_PENDING_STEERING, mirror))
    return entries


def _has_chat_config(state: Any) -> bool:
    """Whether a chat has a `config` (the host sets one on every chat of a configured session)."""
    return isinstance(state, Mapping) and isinstance(state.get("config"), Mapping)


def _chat_config_values(state: Any) -> dict[str, Any]:
    """`ChatState.config.values` -- the chat's own values, or ``{}``."""
    config = state.get("config") if isinstance(state, Mapping) else None
    values = config.get("values") if isinstance(config, Mapping) else None
    return dict(values) if isinstance(values, Mapping) else {}


def _answers_of(state: Any, request_id: str) -> Mapping[str, Any]:
    """The final answers on an input-request part, read from the reduced state.

    The part is "both the live interaction and its durable record": drafts land
    on it while the request is open and `chat/inputCompleted` overlays its own
    answers onto them. Reading it after the reducer runs is the only way to see
    the merge without re-implementing it.
    """
    if not isinstance(state, Mapping):
        return {}
    active = state.get("activeTurn")
    parts = active.get("responseParts") if isinstance(active, Mapping) else None
    for part in parts if isinstance(parts, list) else ():
        if not isinstance(part, Mapping) or part.get("kind") != "inputRequest":
            continue
        request = part.get("request")
        if not isinstance(request, Mapping) or request.get("id") != request_id:
            continue
        answers = request.get("answers")
        return answers if isinstance(answers, Mapping) else {}
    return {}


def _pending_tool_call(state: Any, turn_id: Any, tool_call_id: Any) -> Mapping[str, Any] | None:
    """The tool call *tool_call_id* in the chat's active turn *turn_id*, or None."""
    active = state.get("activeTurn") if isinstance(state, Mapping) else None
    if not isinstance(active, Mapping) or not js.strict_equal(active.get("id"), turn_id):
        return None
    parts = active.get("responseParts")
    for part in parts if isinstance(parts, list) else []:
        call = part.get("toolCall") if isinstance(part, Mapping) else None
        if isinstance(call, Mapping) and js.strict_equal(call.get("toolCallId"), tool_call_id):
            return call
    return None


def _selected_option_rejection(state: Any, action: Mapping[str, Any]) -> str | None:
    """Refuse a `selectedOptionId` the confirmation never offered.

    The reducer resolves the id against the call's `options` and silently
    drops one that matches nothing, so the transcript would record no choice
    while the provider -- told the id -- acted on one. And an option's `kind`
    is "whether this option represents an approval or denial": an approval
    that selects a deny option (or the reverse) is a contradiction the
    provider cannot act on, so it is refused rather than guessed at. An
    unrecognised kind passes (the enum is non-exhaustive).
    """
    selected = action.get("selectedOptionId")
    if not isinstance(selected, str):
        return "selectedOptionId must be a string"
    call = _pending_tool_call(state, action.get("turnId"), action.get("toolCallId"))
    options = call.get("options") if call is not None else None
    option = next(
        (
            o
            for o in (options if isinstance(options, list) else [])
            if isinstance(o, Mapping) and js.strict_equal(o.get("id"), selected)
        ),
        None,
    )
    if option is None:
        return "selectedOptionId does not name an option this confirmation offered"
    approved = js.truthy(action.get("approved"))
    kind = option.get("kind")
    if (kind == "approve" and not approved) or (kind == "deny" and approved):
        return f"option {selected!r} has kind {kind!r}, which contradicts approved"
    return None


def _side_chat_selection(selection: Any) -> dict[str, Any]:
    """`SideChatSelection`, or -32602.

    Two required-field rules and one prose MUST, all on a value the host
    promises to preserve unchanged for the life of the chat: `text` is required
    and typed `string`, and "MUST be non-empty" (`state.schema.json`
    SideChatSelection). `responsePartId` is optional but typed.
    """
    if not isinstance(selection, Mapping):
        raise errors.invalid_params("source.selection must be an object")
    text = selection.get("text")
    if not isinstance(text, str) or not text:
        raise errors.invalid_params("source.selection.text must be a non-empty string")
    snapshot: dict[str, Any] = {"text": text}
    part_id = selection.get("responsePartId")
    if part_id is not None:
        if not isinstance(part_id, str):
            raise errors.invalid_params("source.selection.responsePartId must be a string")
        snapshot["responsePartId"] = part_id
    return snapshot


def _page_size(limit: Any) -> int:
    """`PaginatedParams.limit` -> a page size, or -32602.

    `limit` is schema-typed `number`, not `integer`, so the old
    `isinstance(limit, int)` gate got both halves wrong on peer-controlled
    input: `3.0` is a perfectly ordinary JSON number and was silently ignored
    (an unbounded page for a client that asked for three), while `true` is not
    a number at all and satisfied `isinstance(..., int)` -- so a JSON boolean
    was honoured as a page size of one.

    Out of range is a caller mistake and says so, rather than quietly meaning
    something else: a negative size would slice entries off the END of the page.
    An oversized one is capped instead, because the schema explicitly lets a
    server "impose its own upper cap".
    """
    if limit is None:
        return _MAX_PAGE
    if isinstance(limit, bool) or not isinstance(limit, int | float):
        raise errors.invalid_params("limit must be a number")
    if limit < 1:
        raise errors.invalid_params("limit must be at least 1")
    # Floored, not rounded: `2.7` promises no more than 2.7 entries.
    return min(int(limit), _MAX_PAGE)


def _encode_cursor(summary: Mapping[str, Any]) -> str:
    """A keyset cursor: the sort key of the last entry on the page.

    Keyset rather than an offset because the catalogue mutates between pages --
    an offset silently skips an entry when a session is disposed mid-walk. The
    encoding is opaque by contract ("clients MUST NOT parse, modify, or persist
    them"); base64url is chosen only so it survives a client that logs it.
    """
    payload = json.dumps([summary["modifiedAt"], summary["resource"]], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        modified_at, resource = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return str(modified_at), str(resource)
    except (ValueError, TypeError):
        # "An unrecognised cursor SHOULD be rejected with an `InvalidParams`
        # error" -- rather than silently restarting from the first page, which
        # would make a client's paging loop never terminate.
        raise errors.invalid_params("unrecognised pagination cursor") from None


class _Publisher:
    """The host's `SessionPublisher`: out-of-turn state, mapped to actions.

    Held by the provider for the life of the session, so every method has to
    tolerate the session having been disposed underneath it. `Sequencer.publish`
    already answers `None` for a channel that no longer exists, so this is
    naturally safe -- but `root/progress` goes through `notify`, which does not
    reduce anything, so it is guarded by the token instead.
    """

    def __init__(self, host: Host, session: _Session, progress_token: str | None) -> None:
        self._host = host
        self._session = session
        self._progress_token = progress_token

    async def customizations_changed(
        self,
        customizations: Sequence[Mapping[str, Any]],
        server_tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        await self._host._replace_customizations(self._session, customizations)
        if server_tools is not None:
            await self._host.sequencer.publish(
                self._session.uri,
                {"type": "session/serverToolsChanged", "tools": list(server_tools)},
            )

    async def changes_published(
        self, changeset: Any, changes: Sequence[Any], *, chat: str | None = None
    ) -> str:
        return await self._host.publish_changeset(self._session.uri, changeset, changes, chat=chat)

    def session_plugins(self) -> list[dict[str, Any]]:
        """`ReadsClientPlugins`: the plugins published into this session."""
        state = self._host.sequencer.state_of(self._session.uri)
        if not isinstance(state, Mapping):
            return []
        found: list[dict[str, Any]] = []
        for client in state.get("activeClients") or []:
            if not isinstance(client, Mapping) or not isinstance(client.get("clientId"), str):
                continue
            for item in client.get("customizations") or []:
                if (
                    isinstance(item, Mapping)
                    and item.get("type") == "plugin"
                    and isinstance(item.get("id"), str)
                    and isinstance(item.get("uri"), str)
                    and isinstance(item.get("name"), str)
                ):
                    plugin = {
                        "id": item["id"],
                        "uri": item["uri"],
                        "name": item["name"],
                        "clientId": client["clientId"],
                    }
                    if isinstance(item.get("nonce"), str):
                        plugin["nonce"] = item["nonce"]
                    found.append(plugin)
        for item in state.get("customizations") or []:
            if (
                isinstance(item, Mapping)
                and item.get("type") == "plugin"
                and isinstance(item.get("id"), str)
                and isinstance(item.get("name"), str)
                and isinstance(item.get("uri"), str)
                and item["uri"].startswith(COPY_SCHEME)
            ):
                found.append({"id": item["id"], "uri": item["uri"], "name": item["name"]})
        return found

    def _plugin_for(self, uri: str) -> dict[str, Any]:
        for plugin in self.session_plugins():
            if uri == plugin["uri"] or uri.startswith(plugin["uri"].rstrip("/") + "/"):
                return plugin
        raise errors.AhpError(-32008, f"{uri} is not inside a plugin published to this session")

    def _plugin_connection(self, plugin: Mapping[str, Any]) -> Connection:
        client_id = plugin["clientId"]
        for connection in self._host._connections:
            if connection.client_id == client_id:
                return connection
        raise errors.AhpError(-32008, f"client {client_id!r} is not connected")

    async def list_plugin_resource(self, uri: str) -> list[Any]:
        plugin = self._plugin_for(uri)
        if "clientId" not in plugin:
            parts = self._host._plugin_copy_at(uri)
            if parts is None:
                raise errors.AhpError(-32008, f"No such resource: {uri}")
            entries = parts[0].entries(parts[1])
            if entries is None:
                raise errors.AhpError(-32008, f"No such directory: {uri}")
            return entries
        return await self._host.list_client_resource(self._plugin_connection(plugin), uri)

    async def read_plugin_resource(self, uri: str) -> bytes:
        plugin = self._plugin_for(uri)
        if "clientId" not in plugin:
            parts = self._host._plugin_copy_at(uri)
            content = parts[0].files.get(parts[1]) if parts is not None else None
            if content is None:
                raise errors.AhpError(-32008, f"No such resource: {uri}")
            return content
        return await self._host.read_client_resource(self._plugin_connection(plugin), uri)

    async def relay_to_client(self, method: str, params: Mapping[str, Any]) -> Any:
        """`RelaysToClients`: the session's request, answered by one of its clients."""
        return await self._host.relay_to_client(self._session.uri, method, params)

    def session_state(self) -> Mapping[str, Any]:
        state = self._host.sequencer.state_of(self._session.uri)
        return state if isinstance(state, Mapping) else {}

    def chat_state(self, chat: str | None = None) -> Mapping[str, Any]:
        """`ObservesChatState`: a chat of this session as reduced; ``{}`` for any other."""
        channel = self._chat_of(chat)
        if channel is None:
            return {}
        state = self._host.sequencer.state_of(channel)
        return state if isinstance(state, Mapping) else {}

    def worker_chat(self, resource: str) -> ProviderChat | None:
        if resource in self._session.provider_chats:
            return _ProviderChat(self._host, self._session, resource)
        return None

    async def activity_changed(self, activity: str | None) -> None:
        action: dict[str, Any] = {"type": "session/activityChanged"}
        if activity is not None:
            action["activity"] = activity
        await self._host.sequencer.publish(self._session.uri, action)
        await self._host._mirror_summary(self._session)

    async def chat_activity_changed(
        self, chat: str, activity: str | None, *, meta: Mapping[str, Any] | None = None
    ) -> None:
        """`PublishesChatActivity`: a chat the session does not own is ignored."""
        if chat != self._session.chat_uri and chat not in self._session.chat_uris:
            return
        action: dict[str, Any] = {"type": "chat/activityChanged"}
        if activity is not None:
            action["activity"] = activity
        if meta:
            action["_meta"] = dict(meta)
        await self._host.sequencer.publish(chat, action)
        await self._host._mirror_summary(self._session)

    async def mcp_server_changed(
        self, customization_id: str, state: Mapping[str, Any], channel: str | None = None
    ) -> None:
        if state.get("kind") == "authRequired":
            # `McpServerAuthRequiredState.resource` is the second of the three
            # advertisement mechanisms `authenticate` MUST honour; recorded
            # before the publish so no client can see a challenge whose
            # resource the host would still refuse a token for. The identifier
            # is the metadata's own `resource` member (RFC 9728).
            metadata = state.get("resource")
            identifier = metadata.get("resource") if isinstance(metadata, Mapping) else None
            if isinstance(identifier, str):
                self._host._advertise_resource(identifier)
        action: dict[str, Any] = {
            "type": "session/mcpServerStateChanged",
            "id": customization_id,
            "state": dict(state),
        }
        if channel is not None:
            action["channel"] = channel
        await self._host.sequencer.publish(self._session.uri, action)
        # An MCP server that needs a credential is something a human has to act
        # on, so it is surfaced at the session level like any other blocked
        # thing -- otherwise the only sign is a customization badge nobody is
        # looking at.
        if state.get("kind") == "authRequired":
            await self._host.sequencer.publish(
                self._session.uri,
                {
                    "type": "session/inputNeededSet",
                    "request": {
                        "kind": "toolAuthentication",
                        "id": f"mcp:{customization_id}",
                        "chat": self._session.chat_uri,
                        "toolCall": {"toolCallId": customization_id, "status": "auth-required"},
                    },
                },
            )
        else:
            await self._host.sequencer.publish(
                self._session.uri,
                {"type": "session/inputNeededRemoved", "id": f"mcp:{customization_id}"},
            )
        await self._host._mirror_summary(self._session)

    async def progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        # "Echoes the `progressToken` the client supplied on the originating
        # request" -- with no token there is nothing to correlate to, so there is
        # nothing to send. A provider may therefore call this unconditionally.
        if self._progress_token is None:
            return
        params: dict[str, Any] = {
            "channel": ROOT_URI,
            "progressToken": self._progress_token,
            "progress": progress,
        }
        if total is not None:
            params["total"] = total
        if message is not None:
            params["message"] = message
        await self._host.sequencer.notify(ROOT_URI, "root/progress", params)

    async def title_changed(self, title: str) -> None:
        await self._host.sequencer.publish(
            self._session.uri, {"type": "session/titleChanged", "title": title}
        )
        await self._host._mirror_summary(self._session)

    async def config_changed(self, values: Mapping[str, Any], *, chat: str | None = None) -> None:
        if chat is None:
            await self._host.sequencer.publish(
                self._session.uri, {"type": "session/configChanged", "config": dict(values)}
            )
        else:
            # Never defaulted to the default chat: no `chat` means the
            # session's own value, which is a different thing to change.
            channel = self._chat_of(chat)
            if channel is None:
                return
            await self._host.sequencer.publish(
                channel, {"type": "chat/configChanged", "config": dict(values)}
            )
        await self._host._persist(self._session)

    def _chat_of(self, chat: str | None) -> str | None:
        """*chat*, if this session owns it, or the default chat for ``None``.

        A chat the session does not own is refused rather than published to:
        a provider holding a stale URI must not write into another session's
        chat, or into one a client disposed.
        """
        if chat is None:
            return self._session.chat_uri
        return chat if chat in self._session.chat_uris else None

    async def background_work_set(self, work: BackgroundWork, *, chat: str | None = None) -> None:
        channel = self._chat_of(chat)
        if channel is None:
            return
        await self._host.sequencer.publish(
            channel, {"type": "chat/backgroundWorkSet", "work": work.to_wire()}
        )

    async def background_work_removed(self, work_id: str, *, chat: str | None = None) -> None:
        channel = self._chat_of(chat)
        if channel is None:
            return
        state = self._host.sequencer.state_of(channel)
        listed = state.get("backgroundWork") if isinstance(state, Mapping) else None
        if not isinstance(listed, list) or not any(
            isinstance(w, Mapping) and w.get("id") == work_id for w in listed
        ):
            # The reducer would no-op; not publishing keeps a removal for work
            # the host never listed (or already removed) out of the replay log.
            return
        await self._host.sequencer.publish(
            channel, {"type": "chat/backgroundWorkRemoved", "id": work_id}
        )

    async def canvas_set(self, canvas: Canvas, *, chat: str | None = None) -> str:
        owner = self._chat_of(chat)
        if owner is None:
            raise errors.AhpError(-32008, f"No such chat: {chat}")
        return await self._host._set_canvas(self._session, owner, canvas)

    async def canvas_removed(self, instance_id: str, *, chat: str | None = None) -> None:
        owner = self._chat_of(chat)
        if owner is None:
            return
        await self._host._remove_canvases(self._session, owner, [instance_id])

    async def open_terminal(
        self,
        title: str,
        *,
        chat: str | None = None,
        cwd: str | None = None,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> ProviderTerminal:
        owner = self._chat_of(chat)
        if owner is None:
            raise errors.AhpError(-32008, f"No such chat: {chat}")
        return await self._host._open_provider_terminal(
            self._session,
            TerminalSessionClaim(self._session.uri, owner, turn_id, tool_call_id),
            title=title,
            cwd=cwd,
        )

    def origin_turn(self, chat: str | None = None) -> OriginTurn | None:
        channel = self._chat_of(chat)
        return None if channel is None else self._session.origin_turns.get(channel)

    async def open_tool_chat(
        self,
        title: str,
        *,
        tool_call_id: str,
        chat: str | None = None,
        interactivity: str = "read-only",
    ) -> ProviderChat:
        parent = self._chat_of(chat)
        if parent is None:
            raise errors.AhpError(-32008, f"No such chat: {chat}")
        return await self._host._open_tool_chat(
            self._session, parent, title, tool_call_id, interactivity
        )

    async def external_turn(
        self,
        text: str,
        run: Callable[[TurnSink], Awaitable[None]],
        *,
        chat: str | None = None,
    ) -> bool:
        channel = self._chat_of(chat)
        if channel is None or channel in self._session.provider_chats:
            # A worker chat's turns are a parent agent's prompts (origin
            # `agent`, `ProviderChat.run_turn`); one opened here would publish
            # them as a user's message.
            return False
        return await self._host._run_external_turn(self._session, channel, text, run, "user")


class _ProviderChat:
    """`ProviderChat`: a worker chat a provider opened, and turns run on it."""

    def __init__(self, host: Host, session: _Session, resource: str) -> None:
        self._host = host
        self._session = session
        self._resource = resource

    @property
    def resource(self) -> str:
        return self._resource

    async def run_turn(
        self,
        text: str,
        run: Callable[[TurnSink], Awaitable[None]],
        *,
        on_end: Callable[[], object] | None = None,
    ) -> bool:
        if self._resource not in self._session.chat_uris:
            return False
        return await self._host._run_external_turn(
            self._session, self._resource, text, run, "agent", on_end=on_end
        )


@dataclass
class _HandedOver:
    """What `moveChat` carries from one session to another, per chat."""

    chats: list[str] = field(default_factory=list)
    chat_changes: dict[str, dict[str, int]] = field(default_factory=dict)
    changesets: dict[str, tuple[Changeset, str]] = field(default_factory=dict)
    reviewed: dict[str, set[str]] = field(default_factory=dict)
    terminals: dict[str, str] = field(default_factory=dict)
    canvases: dict[tuple[str, str], str] = field(default_factory=dict)
    provider_chats: set[str] = field(default_factory=set)
    content: ContentStore | None = None


def _placed(order: Sequence[str], moving: Sequence[str], after: str | None) -> list[str]:
    """*order* with *moving* taken out and put back together, after *after*.

    "`after` places the requested chat immediately after another chat ...
    when it is absent, the requested chat is placed first." Its descendants
    follow it, so a moved hierarchy stays contiguous.
    """
    rest = [uri for uri in order if uri not in moving]
    index = rest.index(after) + 1 if after is not None and after in rest else 0
    return [*rest[:index], *moving, *rest[index:]]


class _ProviderTerminal:
    """`ProviderTerminal`: a read-only terminal channel fed by the agent."""

    def __init__(self, host: Host, session: _Session, resource: str) -> None:
        self._host = host
        self._session = session
        self._resource = resource
        self._done = False

    @property
    def resource(self) -> str:
        return self._resource

    async def write(self, data: str) -> None:
        if self._done or not data:
            return
        await self._host.sequencer.publish(self._resource, {"type": "terminal/data", "data": data})
        self._host._trim_terminal(self._resource)

    async def exited(self, exit_code: int | None = None) -> None:
        if self._done:
            return
        self._done = True
        action: dict[str, Any] = {"type": "terminal/exited"}
        if exit_code is not None:
            action["exitCode"] = exit_code
        await self._host.sequencer.publish(self._resource, action)
        # Retained from here on: written with the session, so the output is
        # still there for a subscriber after a restart.
        await self._host._persist(self._session)


class _Directory:
    """`SessionDirectory`: `open_session` and `close_session`, for one provider."""

    def __init__(self, host: Host, provider_id: str) -> None:
        self._host = host
        self._provider_id = provider_id

    async def open(
        self,
        uri: str,
        *,
        title: str,
        resume_state: Mapping[str, Any],
        working_directories: Sequence[str] = (),
    ) -> bool:
        return await self._host.open_session(
            uri,
            title=title,
            resume_state=resume_state,
            working_directories=working_directories,
            provider_id=self._provider_id,
        )

    async def close(self, uri: str) -> bool:
        session = self._host._sessions.get(uri)
        if session is None or session.provider_id != self._provider_id:
            return False
        return await self._host.close_session(uri)

    def uris(self) -> Sequence[str]:
        return [
            uri
            for uri, session in self._host._sessions.items()
            if session.provider_id == self._provider_id
        ]


def _call_on_end(on_end: Callable[[], object]) -> None:
    """Run a provider's `run_turn(on_end=...)`; a done-callback must not raise."""
    try:
        on_end()
    except Exception:
        _log.exception("a run_turn on_end callback raised")


class _ExternalTurn:
    """An `AgentSession` whose only turn is one the provider is already running.

    `TurnRunner` hands the message to `send_user_message`; for an external turn
    there is nothing to hand it to, so the provider's callback runs instead.
    Cancelling still reaches the real agent session: `_cancel_turn` calls the
    session's own `cancel`, not this one's.
    """

    def __init__(self, run: Callable[[TurnSink], Awaitable[None]]) -> None:
        self._run = run

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        await self._run(sink)

    async def cancel(self, reason: str | None = None) -> None:
        return

    async def aclose(self) -> None:
        return


class _HostSearchSources:
    """What `createSearch` reads from this host: the same data, behind the same gates."""

    def __init__(self, host: Host) -> None:
        self._host = host

    def file_provider(self) -> ResourceProvider | None:
        provider = self._host.resources
        return None if isinstance(provider, NullResourceProvider) else provider

    def inside_jail(self, uri: str) -> bool:
        return self._host._inside_the_jail(uri)

    def may_access(self, info: policy_mod.ConnectionInfo, operation: str, uri: str) -> bool:
        return self._host.policy.may_access_resource(info, operation, uri)

    def sessions(self, info: policy_mod.ConnectionInfo) -> list[SessionDoc]:
        """The sessions `listSessions` would show this peer, most recently modified first."""
        host = self._host
        found: list[tuple[str, SessionDoc]] = []
        for session in host._sessions.values():
            if not host.policy.may_see_channel(info, session.uri):
                continue
            summary = host._full_summary(session)
            title = summary.get("title")
            activity = summary.get("activity")
            found.append(
                (
                    str(summary["modifiedAt"]),
                    SessionDoc(
                        session.uri,
                        title if isinstance(title, str) else session.title,
                        activity if isinstance(activity, str) else None,
                    ),
                )
            )
        found.sort(key=lambda entry: (entry[0], entry[1].uri), reverse=True)
        return [doc for _, doc in found]

    def chat(self, info: policy_mod.ConnectionInfo, uri: str) -> ChatDoc | None:
        """A chat's visible text, if it exists and this peer could subscribe to it."""
        host = self._host
        if host.sequencer.reducer_of(uri) != "chat" or not host.policy.may_see_channel(info, uri):
            return None
        state = host.sequencer.state_of(uri)
        if not isinstance(state, Mapping):
            return None
        turns = [t for t in state.get("turns") or () if isinstance(t, Mapping)]
        active = state.get("activeTurn")
        if isinstance(active, Mapping):
            turns.append(active)
        messages: list[tuple[str, str]] = []
        for turn in turns:
            turn_id = str(turn.get("id"))
            message = turn.get("message")
            if isinstance(message, Mapping) and isinstance(message.get("text"), str):
                messages.append((turn_id, message["text"]))
            for part in turn.get("responseParts") or ():
                if (
                    isinstance(part, Mapping)
                    and part.get("kind") == "markdown"
                    and isinstance(part.get("content"), str)
                ):
                    messages.append((turn_id, part["content"]))
        title = state.get("title")
        return ChatDoc(uri, title if isinstance(title, str) else "", tuple(messages))


@dataclass(frozen=True)
class HostInfo:
    """`InitializeResult.serverInfo`. Informational only; never feature-detect on it."""

    name: str = "ahp-host"
    version: str = "0.0.0"

    def to_wire(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version}


@dataclass
class _Delivery:
    """An automation run whose message waits in an existing chat's queue.

    A `previousSession` run that reuses a session, and every `chat` run,
    "adds `message` to the chat as a queued pending message", and the run's
    lifecycle follows that message rather than the session: `pending` while it
    waits, `running` once a turn starts from it, then that turn's outcome. The
    pending message's id is the run's URI, so a queue entry left behind by a
    process that stopped is recognisable as one (`_drain_queue`).

    `outcome` resolves exactly once, to one of:

    - ``("started", turn_id, task)`` -- `_drain_queue` started a turn from it;
    - ``("cancelled", None, None)`` -- withdrawn, or the run was cancelled;
    - ``("failed", reason, None)`` -- the session or chat went first.
    """

    run_uri: str
    session_uri: str
    chat_uri: str
    outcome: asyncio.Future[tuple[str, Any, Any]]
    #: The turn started from the message, once one has.
    task: asyncio.Task[None] | None = None

    def settle(self, kind: str, detail: Any = None, task: Any = None) -> bool:
        if self.outcome.done():
            return False
        self.outcome.set_result((kind, detail, task))
        return True


def _meta_of(params: Mapping[str, Any]) -> dict[str, Any] | None:
    """A request's ``_meta`` as a copy, or ``None`` when absent, empty or not an object."""
    meta = params.get("_meta")
    return dict(meta) if isinstance(meta, Mapping) and meta else None


@dataclass
class _Session:
    uri: str
    #: The default chat. `SessionState.defaultChat`, and the one a session is
    #: created with.
    chat_uri: str
    provider_id: str
    title: str
    created_at: str
    agent_session: AgentSession | None = None
    #: Agent sessions for chats that run on an agent other than the session's
    #: (`createChat.provider`, AHP 1.1.0), by provider id -- "guests". The first
    #: foreign chat of a provider creates its guest; the last one's disposal
    #: closes it. Never `agent_session`: that one is the session's own.
    guests: dict[str, AgentSession] = field(default_factory=dict)
    #: Foreign chat -> the provider id it runs on. A chat not here runs on the
    #: session's agent. Rebuilt on restore from each chat's `ChatState.provider`.
    chat_providers: dict[str, str] = field(default_factory=dict)
    #: Per provider id, the opaque resume state of a guest that is not running
    #: (restored from the store) or was last saved; resumed lazily on first use.
    guest_resume: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Serialises making or resuming a guest, so two foreign chats of one provider
    #: created at once share one agent session instead of starting two.
    guest_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: Creates in flight per provider that hold its guest but have no route yet
    #: (`_ensure_guest`); a guest is not released while one is pending.
    guest_pending: dict[str, int] = field(default_factory=dict)
    #: The running turn PER CHAT. One slot for the whole session meant a second
    #: chat's turn overwrote the first's handle, so `chat/turnCancelled` on chat
    #: A cancelled whichever chat had started most recently -- with no terminal
    #: action on the victim, which was then pinned at `activeTurn` forever and
    #: rejected every later turn as "a turn is already active". Bricked, and
    #: silently. Found by driving the Python client against this host.
    turns: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    #: Chats whose turn was still running when `Host.drain` gave up waiting for
    #: it. Written into the store when the host persists the session at
    #: `aclose()`, so the next process knows these turns were cut off by a
    #: deliberate restart -- and may carry them on -- rather than by a crash.
    interrupted: set[str] = field(default_factory=set)
    #: When each of those turns started, on the host's monotonic clock. Only
    #: the turn task itself measures its own `duration`, and a turn ENDED FROM
    #: OUTSIDE -- `disposeSession`, `disposeChat` -- has to state one too:
    #: `duration` is required on every terminal chat action, and the hardcoded
    #: zero it would otherwise carry renders as an instantaneous turn.
    turn_started: dict[str, float] = field(default_factory=dict)
    #: The runner of each chat's turn in flight, for steering into it.
    runners: dict[str, TurnRunner] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    #: The summary the root channel was last told about. `root/sessionSummaryChanged`
    #: carries only fields that changed, so the host has to remember what it sent.
    published_summary: dict[str, Any] = field(default_factory=dict)
    #: The same, per chat, for `session/chatUpdated`. Without it the entries in
    #: `SessionState.chats[]` were written once at `session/chatAdded` and never
    #: again, so a client rendering its chat tabs from that list showed every
    #: chat idle, unnamed and stamped with its creation time forever.
    published_chats: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Handed to the provider, and kept here so the host can publish on the
    #: session's behalf too.
    publisher: SessionPublisher | None = None
    #: Before/after bytes for this session's changesets. Per-session and dies
    #: with it: a diff cache, not a filesystem.
    content: ContentStore = field(default_factory=ContentStore)
    #: Changeset URI -> catalogue entry, for the channels this session owns.
    changesets: dict[str, Changeset] = field(default_factory=dict)
    #: Changeset URI -> the file ids currently marked reviewed. Held here
    #: because `changeset/contentChanged` replaces the file list wholesale, so
    #: a republish has to restate them or the ticks vanish.
    reviewed: dict[str, set[str]] = field(default_factory=dict)
    #: `SessionSummary.changes` -- the roll-up a session list renders. On the
    #: session object rather than in the session channel's state, because
    #: `SessionState` declares no such key: writing it there served an
    #: undeclared field to every later subscriber while the ones already
    #: subscribed never converged, there being no action that carries it.
    changes: dict[str, int] | None = None
    #: Changeset URI -> the chat it is scoped to (1.0.0), for the chat-owned
    #: ones. A changeset absent here is session-level and goes in
    #: `SessionState.changesets`; one listed here goes in that chat's
    #: `ChatState.changesets` instead.
    changeset_chats: dict[str, str] = field(default_factory=dict)
    #: Chat URI -> `ChatSummary.changes`, held here for the same reason as
    #: `changes`: no chat action carries it, so it travels only in the
    #: catalogue (`session/chatUpdated`) and the compact summary.
    chat_changes: dict[str, dict[str, int]] = field(default_factory=dict)
    #: Terminals a provider opened (`SessionPublisher.open_terminal`), by
    #: channel URI -> owning chat. Persisted and restored with the session, so
    #: a tool result's terminal stays subscribable after it exits (1.0.0).
    terminals: dict[str, str] = field(default_factory=dict)
    #: Chats a provider opened for its own workers (`open_tool_chat`). Their
    #: turns are the provider's callbacks, so cancelling one cancels only that
    #: callback -- never the session's agent, which is busy with other things.
    provider_chats: set[str] = field(default_factory=set)
    #: Worker chat -> the turn it was opened under (`origin_turn`). Runtime
    #: only: a resumed run opens its workers afresh, under the resumed turn.
    origin_turns: dict[str, OriginTurn] = field(default_factory=dict)
    #: Live canvases (1.0.0): (chat, provider's instance id) -> `ahp-canvas:`
    #: channel, in the order they were added. Runtime only -- a canvas's
    #: source URL "MUST NOT be reused from persisted state after a provider
    #: or host restart", so neither the channels nor the references persist.
    canvases: dict[tuple[str, str], str] = field(default_factory=dict)
    #: Opaque provider state a previous run persisted. Round-tripped, never
    #: interpreted: only the provider knows what it means.
    resume_state: Mapping[str, Any] | None = None
    #: The latest ``subscribe`` ``_meta`` of a client that may drive the session
    #: (`Host._note_open_meta`), handed to the provider when the agent is resumed.
    open_meta: Mapping[str, Any] | None = None
    #: `(plugin id, nonce)` pairs already expanded, so a republication with an
    #: unchanged nonce does not cost a round trip per child file.
    expanded_plugins: set[tuple[Any, Any]] = field(default_factory=set)
    #: `activeClients` clientId -> principal that published the entry. `clientId`
    #: is client-asserted and not unique, so it cannot say whose an entry is; a
    #: non-owner may only touch entries its own principal published. An entry
    #: with no record (restored ones come back empty) is the owner's to change.
    active_publishers: dict[str, str | None] = field(default_factory=dict)
    #: Top-level customization ids the HOST put in `SessionState.customizations`
    #: on someone else's behalf -- a client's expanded plugin, an automation's
    #: captured copy. A provider's full replacement keeps them.
    contributed_customizations: set[str] = field(default_factory=set)
    #: Chats the CURRENT agent session has been told about through
    #: `HostsChats.chat_opened`. Per agent session, so one that comes up late
    #: (bring-up, a lazy resume) is told about exactly the chats it missed.
    opened_chats: set[str] = field(default_factory=set)
    #: Chats whose complete config values the agent could not be told
    #: (`Host._tell_chat_config` raised). Such an agent would fall back to the
    #: session's values, which may be looser than the chat's own, so its turns
    #: are refused until a later delivery succeeds (fail closed).
    undelivered_chats: set[str] = field(default_factory=set)
    #: Per chat, the pending-message ids already handed to the agent -- as a
    #: turn or as steering. "Hosts MUST reject edits or client removals that
    #: they can no longer honor after handoff" (1.1.0): an id is marked BEFORE
    #: the agent is offered it, so an edit racing the handoff is refused too,
    #: and a re-set of a consumed id cannot run the same input twice.
    handed_off: dict[str, set[str]] = field(default_factory=dict)
    #: Per chat, the steering messages handed to an agent that `RetractsSteering`
    #: during the running turn (id to the pending entry's kind-less message).
    #: They have left the pending list, so a client removal finds them here, and
    #: only a successful `unsteer` makes that removal stand. Cleared at turn end.
    steered: dict[str, set[str]] = field(default_factory=dict)
    #: The principal of the connection that created the session (the policy's
    #: optional `principal_of`), persisted in the store's metadata. ``None`` for
    #: a session a provider opened, or under a policy with no such hook.
    principal: str | None = None

    def running(self, chat: str | None = None) -> list[asyncio.Task[None]]:
        """Live turn tasks -- for one chat, or for the whole session.

        Both scopes are real. A changeset commit races the agent's writes on
        ANY chat, so it asks the session; a cancel addresses exactly one.
        """
        if chat is not None:
            task = self.turns.get(chat)
            return [task] if task is not None and not task.done() else []
        return [t for t in self.turns.values() if not t.done()]

    #: Every chat this session owns, default included. A set rather than a
    #: single URI because `createChat` exists -- and because the summary rules
    #: aggregate across all of them, not just the default.
    chat_uris: set[str] = field(default_factory=set)

    @property
    def annotations_uri(self) -> str:
        """ "The channel URI is derived from the session URI by appending
        `/annotations`." One per session, always."""
        return f"{self.uri}/annotations"


def _unix_ms() -> int:
    """Milliseconds since the epoch, as the terminal actions declare."""
    return int(time.time() * 1000)


def _cwd_uri(path: str) -> str:
    """A shell-reported path as a `file:` URI, or unchanged if it is not one.

    A relative path cannot become a URI, and a shell that reports one has told
    us something we cannot convert -- passing it through unchanged is more
    honest than inventing a root to resolve it against.
    """
    if path.startswith("file:"):
        return path
    candidate = Path(path)
    if not candidate.is_absolute():
        return path
    return uri_from_path(candidate)


def _entry_id(change: FileChange) -> str:
    """The id `file_entry` will give this change. Kept in step with it."""
    if change.after is not None:
        return change.renamed_to or change.uri
    return change.uri


def _published_title(state: Any) -> str:
    """`SessionState.title` as the sequencer holds it, or the default."""
    if isinstance(state, Mapping):
        title = state.get("title")
        if isinstance(title, str) and title:
            return title
    return _DEFAULT_SESSION_TITLE


def _first_working_directory(state: Any) -> str | None:
    """The session's first working directory, as a URI, or None."""
    if not isinstance(state, Mapping):
        return None
    directories = state.get("workingDirectories")
    if not isinstance(directories, list):
        return None
    return next((d for d in directories if isinstance(d, str)), None)


def _turn_id_of(state: Any) -> str:
    """The chat's active turn id, or the empty string.

    `chat/toolCallComplete` requires a `turnId` and the reducer matches on it,
    so a synthesised completion has to name the turn the call belongs to.
    """
    if isinstance(state, Mapping):
        active = state.get("activeTurn")
        if isinstance(active, Mapping) and isinstance(active.get("id"), str):
            return str(active["id"])
    return ""


def _promotion_rank(bits: int) -> int:
    """How strongly a chat's activity bits claim the session summary. 0 = not.

    `InputNeeded` shares a bit with `InProgress` -- it is `(1 << 3) | (1 << 4)`
    -- so it is tested as a whole, never by equality, and it has to be tested
    before `InProgress` or every blocked chat reads as merely busy.
    """
    if bits & SessionStatus.INPUT_NEEDED == SessionStatus.INPUT_NEEDED:
        return 3
    if bits & SessionStatus.ERROR:
        return 2
    if bits & SessionStatus.IN_PROGRESS:
        return 1
    return 0


def _title_from(text: str) -> str | None:
    """A session title from the user's first message, or None if there is none.

    Deliberately dumb: the first line, whitespace collapsed, cut at a word
    boundary. A summary is what a model is for; this is a label, and a rough
    label beats three rows all reading "New Session".
    """
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    collapsed = " ".join(first.split())
    if not collapsed:
        return None
    if len(collapsed) <= _TITLE_LIMIT:
        return collapsed
    # The ellipsis is a character of the title, so it comes out of the budget --
    # on BOTH branches. Cutting at the limit and then appending overshot by one,
    # and by two when the first word is longer than the limit: `rsplit` finds no
    # space, hands back the whole cut, and the length guard waves it through. A
    # pasted URL yielded 62 characters against a 60-character cap.
    body = _TITLE_LIMIT - 1
    cut = collapsed[: body + 1]
    # Break on the last space so a title never ends mid-word -- unless the
    # first word is itself longer than the limit, where there is no boundary
    # to find and a hard cut is the only option.
    spaced = cut.rsplit(" ", 1)[0] if " " in cut else ""
    return f"{spaced if len(spaced) >= _TITLE_LIMIT // 2 else collapsed[:body]}…"


def _keep_decisions(new: Mapping[str, Any], old: Mapping[str, Any] | None) -> dict[str, Any]:
    """*new*, with the enablement *old* carried where *new* leaves it out.

    Matched by id and type, recursively through `children`. The fields are
    the ones `session/customizationToggled` writes
    (`applyCustomizationEnablement`): `enablement` on a plugin or MCP server,
    `enabled` on any other entry. Absent is the test (`in`), never falsiness:
    an explicit `enabled: false` or `enablement: []` is a statement.
    """
    merged = dict(new)
    if old is None or old.get("type") != new.get("type"):
        return merged
    field_name = "enablement" if new.get("type") in ("plugin", "mcpServer") else "enabled"
    if field_name not in new and field_name in old:
        merged[field_name] = copy.deepcopy(old[field_name])
    children, previous = new.get("children"), old.get("children")
    if isinstance(children, list) and isinstance(previous, list):
        by_id = {
            c["id"]: c for c in previous if isinstance(c, Mapping) and isinstance(c.get("id"), str)
        }
        merged["children"] = [
            _keep_decisions(child, by_id.get(child.get("id")))
            if isinstance(child, Mapping)
            else child
            for child in children
        ]
    return merged


def _fork_turn_id(params: Mapping[str, Any]) -> str | None:
    """`createSession.fork.turnId`, or ``None`` for "the whole chat"."""
    fork = params.get("fork")
    turn_id = fork.get("turnId") if isinstance(fork, Mapping) else None
    return turn_id if isinstance(turn_id, str) else None


def _turns_through(turns: Any, turn_id: str) -> list[Mapping[str, Any]]:
    """*turns* from the first through *turn_id* inclusive, deep-copied; ``[]`` if absent."""
    if not isinstance(turns, list):
        return []
    for index, turn in enumerate(turns):
        if isinstance(turn, Mapping) and js.strict_equal(turn.get("id"), turn_id):
            return copy.deepcopy([t for t in turns[: index + 1] if isinstance(t, Mapping)])
    return []


def _with_origin(
    summary: dict[str, Any], origin: Mapping[str, Any] | None, provider: str | None = None
) -> dict[str, Any]:
    """`ChatSummary.origin` -- where a forked or side chat came from.

    On the SUMMARY, not only on the chat channel's own state. The client builds
    its chat list from `SessionState.chats[]` and reads `origin` from there, so
    a side chat whose origin lives only on its own channel opens correctly and
    is then indistinguishable from an ordinary chat in the UI.
    """
    if origin is not None:
        summary["origin"] = dict(origin)
    if provider is not None:
        # `ChatSummary.provider`: an identity field like `origin`, so on the entry
        # and never in `_CHAT_SUMMARY_FIELDS` (`session/chatUpdated` cannot carry it).
        summary["provider"] = provider
    return summary


#: The connection whose `dispatchAction` is being published, while it is. Read
#: by `_AutomationCatalogue.delivers`, which runs inside `Sequencer.publish` and
#: is handed only the envelope -- whose `origin` names a client-asserted
#: `clientId`, not who sent it.
_DISPATCHER: contextvars.ContextVar[Connection | None] = contextvars.ContextVar(
    "_DISPATCHER", default=None
)

#: Catalogue envelopes whose sender `_AutomationCatalogue` remembers. Above the
#: sequencer's per-channel replay limit, so nothing still replayable is forgotten.
_REMEMBERED_ORIGINATORS: Final = 4096


class _AutomationCatalogue:
    """What each subscriber may see of the shared automation catalogue.

    The catalogue is one channel with one state, so ownership cannot be applied
    by who may subscribe: this is asked per subscriber instead, for the snapshot
    and for every envelope. A subscriber that is not a `Connection` (nothing in
    this library) is shown everything.
    """

    def __init__(self, host: Host) -> None:
        self._host = host
        #: serverSeq -> the principal of the connection that dispatched it.
        self._originators: dict[int, str | None] = {}

    def originated(self, envelope: Mapping[str, Any] | None, connection: Connection) -> None:
        """Remember who dispatched *envelope*, for its replay."""
        seq = envelope.get("serverSeq") if envelope is not None else None
        if not isinstance(seq, int):
            return
        self._originators[seq] = self._host._principal_of(connection)
        while len(self._originators) > _REMEMBERED_ORIGINATORS:
            del self._originators[next(iter(self._originators))]

    def _sent_by(self, subscriber: Subscriber, envelope: Mapping[str, Any]) -> bool:
        """Whether *subscriber* is who dispatched *envelope*, as far as can be told.

        By principal: the `clientId` in `origin` is client-asserted, so a peer
        could pick another's and be sent their definitions -- refusals
        included -- live and on every replay. Only when neither side has a
        principal is the clientId match all there is to go on.
        """
        if not isinstance(subscriber, Connection):
            return True
        seq = envelope.get("serverSeq")
        if isinstance(seq, int) and seq in self._originators:
            sender = self._originators[seq]
        else:
            dispatcher = _DISPATCHER.get()
            sender = self._host._principal_of(dispatcher) if dispatcher is not None else None
        return sender == self._host._principal_of(subscriber)

    def _entry(self, subscriber: Subscriber, resource: Any) -> bool:
        host = self._host
        if not isinstance(subscriber, Connection) or not isinstance(resource, str):
            return True
        if resource not in host._automation_owners:
            return False
        return host._may_manage_automation(subscriber, resource, host._automation_owners[resource])

    def state(self, subscriber: Subscriber, state: Any) -> Any:
        entries = state.get("entries") if isinstance(state, Mapping) else None
        if not isinstance(entries, list):
            return state
        kept = [
            e
            for e in entries
            if isinstance(e, Mapping) and self._entry(subscriber, e.get("resource"))
        ]
        return state if len(kept) == len(entries) else {**state, "entries": kept}

    def delivers(self, subscriber: Subscriber, envelope: Mapping[str, Any]) -> bool:
        if (
            isinstance(subscriber, Connection)
            and not self._host._names_principals()
            and not callable(getattr(self._host.policy, "may_manage_automation", None))
        ):
            # No principal and no policy hook: nothing to filter by, so every
            # client sees every echo, as before ownership existed.
            return True
        origin = envelope.get("origin")
        if (
            isinstance(origin, Mapping)
            and origin.get("clientId") == subscriber.client_id
            and self._sent_by(subscriber, envelope)
        ):
            # Its own action, accepted or rejected: it needs the echo to
            # reconcile its optimistic copy.
            return True
        action = envelope.get("action")
        if not isinstance(action, Mapping) or "rejectionReason" in envelope:
            # A refusal is the originator's alone: it names an automation the
            # others may not own.
            return False
        automation = action.get("automation")
        resource = automation.get("resource") if isinstance(automation, Mapping) else None
        resource = resource or action.get("resource")
        if not isinstance(resource, str):
            # No resource to judge by (createRequested carries the definition
            # and the host has not minted one yet): only the originator, above.
            return False
        return self._entry(subscriber, resource)


class Host:
    """An AHP host over one or more client connections.

    A :class:`~ahp_host.core.policy.Policy` is **required**: there is no
    default and no convenience function that binds a socket. Every trust
    decision belongs to the embedding application (ADR/`policy.py`).
    """

    def __init__(
        self,
        provider: AgentProvider | Sequence[AgentProvider],
        policy: Policy,
        *,
        info: HostInfo | None = None,
        supported_versions: Sequence[str] = DEFAULT_SUPPORTED_VERSIONS,
        wire_log: Path | None = None,
        wire_log_mask: ContentMasker | None = None,
        sequence_file: Path | None = None,
        root_config: RootConfig | None = None,
        resources: ResourceProvider | None = None,
        watcher: ResourceWatcher | None = None,
        max_watches_per_connection: int = 32,
        max_read_bytes: int | None = DEFAULT_MAX_READ_BYTES,
        audit: AuditSink | None = None,
        telemetry: Mapping[str, str] | None = None,
        store: SessionStore | None = None,
        terminals: TerminalBackend | None = None,
        default_directory: str | None = None,
        completion_trigger_characters: Sequence[str] | None = None,
        outbox_limit: int = DEFAULT_OUTBOX_LIMIT,
        claim_gated_actions: Collection[str] = CLAIM_GATED_ACTIONS,
        automations: AutomationStore | None = None,
        automation_history: int = DEFAULT_AUTOMATION_HISTORY,
        max_content_bytes: int | None = DEFAULT_MAX_STORE_BYTES,
        run_credentials: RunCredentials | None = None,
        multiple_chat_providers: bool = False,
        fonts: Sequence[Mapping[str, Any]] | None = None,
        search_limits: SearchLimits | None = None,
        quota_sources: Mapping[str, QuotaSource] | None = None,
    ) -> None:
        if policy is None:  # pragma: no cover - defensive; typing already forbids it
            raise ValueError("a Policy is required; there is no default")
        providers: list[AgentProvider] = (
            list(provider) if isinstance(provider, (list, tuple)) else [provider]  # type: ignore[list-item]
        )
        if not providers:
            raise ValueError("a Host needs at least one provider")
        #: Every agent this host serves, by provider id, in the order given --
        #: the order `RootState.agents` lists them in.
        self.providers: dict[str, AgentProvider] = {}
        for each in providers:
            provider_id = each.agent.provider
            if provider_id in self.providers:
                raise ValueError(f"two providers share the id {provider_id!r}")
            self.providers[provider_id] = each
        #: The default agent: the first given. It serves a `createSession` that
        #: names no provider, and any restored session whose provider this host
        #: no longer serves (an id renamed since it was stored).
        self.provider: AgentProvider = providers[0]
        self.policy = policy
        quota_map = dict(quota_sources or {})
        for provider_id, each in self.providers.items():
            quota_source = getattr(each, "quota_source", None)
            if quota_source is not None:
                if provider_id in quota_map:
                    raise ValueError(f"two quota sources share the id {provider_id!r}")
                quota_map[provider_id] = quota_source
        if any(not isinstance(key, str) or not key for key in quota_map):
            raise ValueError("quota source ids must be non-empty strings")
        self._quotas = Quotas(quota_map)
        # A policy that shares sessions says when a grant changes, so the host
        # can re-persist the session and drop subscriptions the change ends.
        listen = getattr(policy, "add_grants_listener", None)
        if callable(listen):
            listen(self._on_grants_changed)
        #: Advertise `InitializeResult.multipleChatProviders` (AHP 1.1.0): a chat
        #: may run on an agent other than its session's (`createChat.provider`).
        #: Opt-in because it changes what a session persists: it keeps one agent
        #: session per foreign provider, and the chats routed to them. Without
        #: it a `createChat` that names a `provider` is `InvalidParams`.
        self.multiple_chat_providers = multiple_chat_providers
        self.info = info or HostInfo()
        self.supported_versions = tuple(supported_versions)
        # Without `sequence_file` the counter restarts with the process, which
        # is right for a host whose sessions do not outlive it and wrong for one
        # whose do -- see `core/seq.py`. No path is chosen on the embedder's
        # behalf.
        self.sequencer = Sequencer(
            allocator=FileSequence(sequence_file) if sequence_file is not None else None
        )
        #: Every provider request suspended on a client. ADR 0005 -- one
        #: registry, so elicitation, tool confirmation and auth step-up cannot
        #: each grow their own lifetime and cancellation rules.
        self.pending = PendingRequests()
        #: `x-createModelResponse` (`ext-model-responses`): one private,
        #: unpersisted channel per call. See `core/model_responses.py`.
        self._model_responses = ModelResponses(self.sequencer)
        #: `createSearch`: one public `ahp-search:` channel per search, run as
        #: the connection that created it. See `core/search.py`.
        self._searches = Searches(
            self.sequencer,
            _HostSearchSources(self),
            limits=search_limits,
            on_release=self._channel_dropped,
        )
        #: Requests the HOST initiates. `resource*` is symmetrical -- "MAY be
        #: sent in either direction" -- and a client publishes plugin URIs that
        #: only the client can read.
        self.outbound = OutboundRequests()
        #: Seconds a relayed agent request (`RelaysToClients`) waits for its client; ``None`` waits
        #: for as long as the connection lives. A plain attribute, so a test or an embedder can
        #: shorten it after construction.
        self.client_relay_timeout: float | None = RELAY_TIMEOUT
        self._sessions: dict[str, _Session] = {}
        #: Set by `aclose` once it has persisted every session: from then on
        #: `_persist` writes nothing (see there).
        self._closing = False
        self._connections: set[Connection] = set()
        self._background: set[asyncio.Task[None]] = set()
        # No default schema, for the same reason there is no default Policy.
        # Without one `RootState.config` stays absent, the reducer's own guard
        # drops every `root/configChanged`, and the host accepts nothing -- the
        # status quo, but now on purpose rather than by accident.
        self.root_config = root_config
        # A host does not acquire a filesystem by being upgraded. The default
        # answers NotFound to everything, and installing something else is an
        # explicit act by the embedder.
        self.resources: ResourceProvider = resources or NullResourceProvider()
        # No default watcher either: a host that exposes no resources has
        # nothing to watch, and starting a poller over a directory the embedder
        # never named would be inventing access it did not grant.
        self.watcher = watcher
        self._max_watches = max_watches_per_connection
        #: The largest `resourceRead` this host will answer. Public because an
        #: embedder serving large assets has to be able to raise it -- and
        #: `None` removes the bound entirely, which is what the host did before
        #: anyone measured what a 64 MiB file costs.
        self.max_read_bytes = max_read_bytes
        self._watches: dict[str, _Watch] = {}
        #: Changeset operations that can be invoked: those the embedder registered
        #: (`register_operation`) and those a provider declared
        #: (`ProvidesOperations`, added just below). This library ships none of its
        #: own, so a host with neither has none.
        self._operations: dict[str, OperationHandler] = {}
        #: Operation id -> the provider that declared it (`ProvidesOperations`).
        self._provider_operations: dict[str, str] = {}
        for provider_id, each in self.providers.items():
            if not isinstance(each, ProvidesOperations):
                continue
            for op_id, handler in each.changeset_operations().items():
                first = self._provider_operations.get(op_id)
                if first is not None:
                    raise ValueError(
                        f"operation {op_id!r} is declared by providers {first!r} "
                        f"and {provider_id!r}"
                    )
                self._operations[op_id] = handler
                self._provider_operations[op_id] = provider_id
        # Decisions, not conversation. Absent by default: a host that records
        # nothing is the honest default for one that cannot say where the
        # record would go.
        self.audit = audit
        # `InitializeResult.telemetry`: signal -> `ahp-otlp:` URI. Absent
        # entirely by default, which is what "a host that emits no telemetry"
        # looks like -- advertising a channel nothing ever publishes to is
        # worse than advertising none.
        self.telemetry = dict(telemetry or {})
        # `InitializeResult.defaultDirectory` -- "suggested default directory
        # for remote filesystem browsing". Without it a client has no idea
        # where this host's workspace is and browses from `/`: the measured VS
        # Code trace asks for `file:///` and `file:///.vscode/settings.json`,
        # which is the filesystem root, not anything anybody meant.
        self.default_directory = default_directory
        #: Font files offered to clients for display
        #: (`InitializeResult._meta["ahp-py/fonts"]`,
        #: `ahp_protocol.ext.fonts`). `None` -- the embedder said nothing --
        #: declares no fonts at all; an empty list means the same thing and is
        #: normalised to `None` so the key never appears empty.
        self.fonts: list[dict[str, Any]] | None = (
            [dict(each) for each in fonts] if fonts is not None else None
        ) or None
        if problems := [
            f"fonts[{index}]: {'; '.join(check_declaration(each))}"
            for index, each in enumerate(self.fonts or [])
            if check_declaration(each)
        ]:
            raise ValueError("malformed font declaration: " + "; ".join(problems))
        # Advertised only when the provider can actually answer. A trigger
        # character is a promise that typing it produces suggestions; promising
        # one a provider ignores gives the user an empty picker on every
        # keystroke, which reads as a broken host rather than as an empty
        # result. Gated again at emit time on `Completes`.
        #
        # `None` -- the embedder said nothing -- defers to the providers'
        # own declarations (`DeclaresCompletionTriggers`); anything else,
        # `()` included, is the embedder's final word. See
        # `completion_triggers`.
        self.completion_trigger_characters: tuple[str, ...] | None = (
            tuple(completion_trigger_characters)
            if completion_trigger_characters is not None
            else None
        )
        # Tokens the agent needs for services IT talks to. Host-global, matching
        # the reference implementation -- `authenticate` carries no client
        # identity, so a per-connection store is not observable by a conformant
        # client. The consequence is real and gated: `Policy.may_push_token`.
        self.tokens = TokenStore()
        #: Protected-resource identifiers this host advertised OUTSIDE
        #: `AgentInfo.protectedResources` -- through a live
        #: `ToolCallAuthRequiredState.auth.resource` or an MCP server's
        #: `authRequired` state. "Servers MUST accept any `resource` value they
        #: have themselves advertised through one of these three mechanisms"
        #: (`commands.ts`, authenticate), so `_authenticate`'s gate has to know
        #: about all three, not just the static list. A set that only grows:
        #: the spec keys acceptance on having-been-advertised, not on the
        #: challenge still being open.
        self._dynamic_resources: set[str] = set()
        #: One timer per grant whose token carried `expiresIn` (1.0.0), keyed
        #: like the grant: `(resource, session, customizationId)`, the last two
        #: `None` for an agent-level one, so a targeted timer can neither
        #: replace nor cancel the agent-level grant's. Replaced by the next
        #: push of the same key, cancelled by a revoke of it.
        self._token_expiry: dict[tuple[str, str | None, str | None], asyncio.TimerHandle] = {}
        #: Automation plugin captures (1.0.0) run one at a time, and hand their
        #: copies to `_react_to_automation` as an argument: a copy parked by
        #: resource would outlive an action the host then drops.
        self._capture_lock = asyncio.Lock()
        #: Terminal actions refused from a peer that does not hold the claim.
        #: The default gates what a document names; a multi-trust-domain host
        #: passes `STRICT_CLAIM_GATED_ACTIONS` (see `core/terminals.py`) and
        #: accepts that a viewer can no longer resize the pty to its own
        #: window. A constructor knob because the module docstring promises
        #: one, and `Policy.may_dispatch` can only refuse with the generic
        #: "rejected by policy" instead of the claim-specific reason.
        self._claim_gated: frozenset[str] = frozenset(claim_gated_actions)
        #: Client ids THIS host instance has admitted through `initialize`.
        #: `reconnect` resumes on a client-asserted id alone, so without this
        #: any id is accepted and the client never learns the host has no idea
        #: who it is. Host-scoped rather than connection-scoped: reconnecting
        #: on a new socket is the whole point.
        self._known_clients: set[str] = set()
        #: Connections dropped for not reading. Counted rather than logged only,
        #: because the symptom an operator sees is a reconnect loop.
        self._outbox_overflows = 0
        #: Frames one connection may have outstanding before the host closes it.
        #: The tradeoff is documented on `Connection.enqueue`; the limit is here
        #: because only the embedder knows how far behind a peer may reasonably
        #: fall on their network.
        self.outbox_limit = outbox_limit
        # No path chosen on the embedder's behalf, same as `sequence_file`. The
        # default keeps nothing, which is what a host whose sessions do not
        # outlive it should do.
        self.store: SessionStore = store or InMemorySessionStore()
        self._restored = False
        # Declines every terminal, with a reason. A real backend is arbitrary
        # command execution and belongs in its own distribution -- see
        # `core/terminals.py` and `docs/roadmap.md` section 6.
        self.terminals: TerminalBackend = terminals or RefusingTerminalBackend()
        self._live_terminals: dict[str, _Terminal] = {}
        # Children of a `!command`, keyed by the URI the command minted. These
        # are NOT terminals a client can name: no registered channel, no
        # subscribers, no entry in `RootState.terminals` -- so they cannot live
        # in `_live_terminals`, and for exactly that reason the shutdown sweep
        # never saw them. Cancel a `!sleep 400` turn and the child outlived the
        # turn, `aclose()`, and the host process itself.
        self._oneshot_terminals: dict[str, TerminalProcess] = {}
        # No store, no automations: the capability is not advertised and the
        # catalogue channel never exists, which is what the spec says absence
        # means. An automation outlives the process by definition, so there is
        # no in-memory default to fall back on -- see `core/automations.py`.
        self.automations = automations
        #: Supplies an unattended run its credentials; see `RunCredentials`.
        self.run_credentials = run_credentials
        #: `AutomationCapabilities.runHistoryLimit`: terminal runs shown per
        #: automation before `fetchAutomationRuns` pages in more.
        self.automation_history = max(1, automation_history)
        self._automations: dict[str, AutomationRecord] = {}
        self._catalogue = _AutomationCatalogue(self)
        #: Automation resource -> the principal that created it. Kept after the
        #: automation is removed, so a replayed `automation/removed` is still
        #: delivered only to those who could see the automation.
        self._automation_owners: dict[str, str | None] = {}
        #: Run URI -> the record that owns it, for as long as the run's channel
        #: lives. Kept past the automation's removal, so a run still in flight
        #: answers to its owner. Its `principal` is the run's owner.
        self._run_records: dict[str, AutomationRecord] = {}
        #: (owner hash, plugin id) of a captured plugin copy -> the record that
        #: holds it, for the automations still catalogued.
        self._copy_records: dict[tuple[str, str], AutomationRecord] = {}
        #: Run URI -> the task executing it, while it executes.
        self._run_tasks: dict[str, asyncio.Task[None]] = {}
        #: Runs a client asked to cancel. Read when the run's turn ends, so a
        #: turn cancelled on the run's behalf reads as the run cancelled.
        self._cancelled_runs: set[str] = set()
        #: Run URI -> its message waiting in an existing chat (`_Delivery`).
        self._deliveries: dict[str, _Delivery] = {}
        #: Per automation, serialises resolving `previousSession` and `chat`
        #: targets: "The host resolves targets and starts turns in run creation
        #: order, so overlapping runs share one session instead of each
        #: creating one."
        self._target_locks: dict[str, asyncio.Lock] = {}
        #: Extra history pages `fetchAutomationRuns` has loaded, per automation.
        #: Display state shared by every subscriber, and not worth persisting.
        self._run_pages: dict[str, int] = {}
        self._automations_ready = False
        self._scheduler: asyncio.Task[None] | None = None
        self._schedule_changed = asyncio.Event()
        #: Set by `begin_drain` and never cleared: a drained host is on its way
        #: out, and the only thing that follows is `aclose()`.
        self._draining = False
        #: What each session's content store -- changeset diffs, tool-call
        #: edit previews, `fileEdit` results -- may hold before the least
        #: recently used content is evicted. `None` removes the bound.
        self.max_content_bytes = max_content_bytes
        self.sequencer.observer = self
        self._root_ready = False
        # `wire_log_mask` masks every string the wire log writes, after its credential
        # redaction (`core/wirelog.py`, "Content masking"); the wire itself is untouched.
        self.wire_log = WireLog(wire_log, mask=wire_log_mask) if wire_log is not None else None

    # ─── lifecycle ───────────────────────────────────────────────────────

    async def restore(self) -> int:
        """Bring back sessions a previous run persisted. Returns how many.

        Called once, before serving. Every channel is re-registered under the
        name it was **stored** under, never one derived from the session URI --
        chat and annotations URIs are client-chosen and opaque (invariant 15),
        so a derived name would restore a session whose channels nobody can
        reach.

        A restored session has no live `agent_session`: the provider is asked
        to resume lazily, on the first turn, so a host with a hundred stored
        sessions does not spawn a hundred agent runtimes at startup. A turn a
        deliberate restart cut off is the exception: `_carry_on_after_restart`
        resumes it, and that brings its agent back.
        """
        if self._restored:
            return 0
        self._restored = True
        await self._ensure_root()

        count = 0
        restored: list[tuple[_Session, StoredSession]] = []
        for stored in await self.store.load_all():
            if stored.uri in self._sessions:
                continue
            if not self.policy.may_restore_session(stored.to_json()):
                _log.info("policy declined to restore %s", stored.uri)
                continue
            session = await self._restore_one(stored)
            if session is not None:
                count += 1
                restored.append((session, stored))
        if count:
            await self.sequencer.publish(
                ROOT_URI,
                {"type": "root/activeSessionsChanged", "activeSessions": len(self._sessions)},
            )
        # After restoring, so each directory already lists what was saved.
        for provider_id, provider in self.providers.items():
            if isinstance(provider, OpensSessions):
                try:
                    await provider.attach_directory(_Directory(self, provider_id))
                except Exception:
                    _log.exception("attach_directory failed for %s", provider_id)
        # A provider names the restored sessions that need their agent now,
        # because they hold state it must republish.
        for session, _ in restored:
            provider = self._provider_of(session)
            if not isinstance(provider, ResumesOnRestore):
                continue
            try:
                wanted = provider.resume_on_restore(session.resume_state or {})
            except Exception:
                _log.exception("resume_on_restore failed for %s", session.uri)
                wanted = False
            if wanted:
                await self._resume_if_restored(session)
        # Last, once every session and directory is in place: this starts
        # turns, and a turn may touch any of them.
        for session, stored in restored:
            try:
                await self._carry_on_after_restart(session, stored)
            except Exception:
                # One session's trouble (its store write, its agent) must not
                # stop the host from starting with the others.
                _log.exception("could not carry on %s after a restart", session.uri)
        return count

    async def _carry_on_after_restart(self, session: _Session, stored: StoredSession) -> None:
        """Pick up the work a previous process left unfinished in *session*.

        Two things, and only these. Chats the previous host recorded as cut
        off by a **deliberate** restart (`interrupted_by_restart`, written
        when `drain()` hit its deadline) have their failed turn resumed --
        exactly once: the record is cleared and persisted BEFORE anything
        starts, because a turn that takes the host down would otherwise be
        resumed by every process that follows it, forever. A turn a crash
        interrupted is not in that list; it is left failed and resumable for
        the user to decide on, since nobody asked for the restart and the
        agent may be what crashed.

        Then pending messages the chat was restored with. A drain accepts them
        but does not start them (`_drain_queue` holds), so they were waiting
        for exactly this: a process that will run them. The normal queue path
        starts one only when the chat is idle, so a chat that was just resumed
        waits for its turn to end like any other. A session an automation run
        created is left alone on both counts (`_started_by_automation`).
        """
        if stored.interrupted_by_restart:
            # `session.interrupted` is empty on a fresh session, so this
            # writes the record away.
            await self._persist(session)
            with contextlib.suppress(Exception):
                await self.store.flush()
            for chat in stored.interrupted_by_restart:
                if chat in session.chat_uris and not self._started_by_automation(session):
                    await self._resume_interrupted_turn(session, chat)
        if self._started_by_automation(session):
            # Its queued messages would run without the run's credentials too:
            # they wait for a client, whose next turn drains them as usual.
            return
        for chat in sorted(session.chat_uris):
            await self._drain_queue(session, chat)

    def _started_by_automation(self, session: _Session) -> bool:
        """Whether an automation run created *session* (`origin.kind`).

        Such a session's turns are never resumed by the host on its own after
        a restart. Its agent session was made with what `RunCredentials`
        supplied for the run, and a restored one has none: resuming would run
        the owner's work without their credentials (or with whatever the host
        has instead), under a run record a restart has already marked failed.
        The turn is left failed and resumable, as a crash leaves one, for
        someone with a connection to resume.
        """
        state = self.sequencer.state_of(session.uri)
        origin = state.get("origin") if isinstance(state, Mapping) else None
        return isinstance(origin, Mapping) and origin.get("kind") == "automation"

    async def _resume_interrupted_turn(self, session: _Session, chat: str) -> None:
        """Reopen *chat*'s latest turn, if the restart is what failed it, and run it.

        The same two steps a client's `chat/turnResume` takes -- validation,
        then the reducer reopening the turn and the agent continuing it -- so
        everything that can refuse a resume still can. The error type is
        checked too: a list entry whose latest turn failed for some other
        reason (the chat moved on between the drain and the restart) is not a
        turn this restart owes anyone.
        """
        state = self.sequencer.state_of(chat)
        turns = state.get("turns") if isinstance(state, Mapping) else None
        latest = turns[-1] if isinstance(turns, list) and turns else None
        parts = latest.get("responseParts") if isinstance(latest, Mapping) else None
        final = parts[-1] if isinstance(parts, list) and parts else None
        error = final.get("error") if isinstance(final, Mapping) else None
        if (
            not isinstance(state, Mapping)
            or not isinstance(latest, Mapping)
            or not isinstance(error, Mapping)
            or error.get("errorType") != _RESTART_ERROR_TYPE
        ):
            return
        action = {"type": "chat/turnResume", "turnId": latest.get("id")}
        reason = self._resume_rejection(chat, state, action)
        if reason is not None:
            _log.info("not resuming %s after the restart: %s", chat, reason)
            return
        await self.sequencer.publish(chat, action)
        try:
            await self._start_turn(session, chat, action, resume=True)
        except Exception:
            # The reducer has already reopened the turn, and with nothing
            # running it the chat would refuse every later turn as "already
            # active", for good. Failed again -- still resumable, so the user
            # can try once more -- rather than left wedged.
            _log.exception("could not resume %s after the restart", chat)
            await self.sequencer.publish(
                chat,
                {
                    "type": "chat/error",
                    "turnId": latest.get("id"),
                    "part": _restart_error_part(resumable=True),
                    "duration": 0,
                },
            )

    async def open_session(
        self,
        uri: str,
        *,
        title: str,
        resume_state: Mapping[str, Any],
        working_directories: Sequence[str] = (),
        provider_id: str | None = None,
    ) -> bool:
        """Open a session no client created, for a conversation that exists elsewhere.

        For an embedder whose agent's sessions are started outside this host --
        on another machine, in another app -- and should still be listed and
        driven here. The provider must be a `ResumableAgentProvider`: the
        session's agent comes from `resume_session` with *resume_state*, which
        is how the provider learns which conversation it is. It is persisted
        like any other session, so after a restart `restore()` brings it back
        and calling this again only makes sure its agent is running.

        Returns whether a session was created. Raises `AhpError` if the agent
        could not be started, and `ValueError` if *uri* names some other channel.
        """
        provider_id = provider_id or self.provider.agent.provider
        if provider_id not in self.providers:
            raise ValueError(f"no provider {provider_id!r} on this host")
        if not isinstance(self.providers[provider_id], ResumableAgentProvider):
            raise TypeError("open_session needs a ResumableAgentProvider")
        await self._ensure_root()
        existing = self._sessions.get(uri)
        if existing is not None:
            await self._resume_if_restored(existing)
            return False
        if self.sequencer.has_channel(uri):
            raise ValueError(f"{uri} is already a channel of another kind")

        chat_uri = f"ahp-chat:/{uuid.uuid4()}"
        created_at = now_iso()
        session = _Session(
            uri=uri,
            chat_uri=chat_uri,
            provider_id=provider_id,
            title=title,
            created_at=created_at,
            resume_state=dict(resume_state),
            content=self._content_store(),
        )
        session.chat_uris.add(chat_uri)
        session.publisher = _Publisher(self, session, None)
        session_state: dict[str, Any] = {
            "provider": session.provider_id,
            "title": title,
            "status": _STATUS_IDLE,
            "lifecycle": "creating",
            "activeClients": [],
            "chats": [],
        }
        if working_directories:
            session_state["workingDirectories"] = list(working_directories)
        await self.sequencer.register_channel(uri, session_state, "session")
        chat_state: dict[str, Any] = {
            "resource": chat_uri,
            "title": _DEFAULT_CHAT_TITLE,
            "status": _STATUS_IDLE,
            "modifiedAt": created_at,
            "turns": [],
        }
        self._seed_chat(chat_state, session_state)
        await self.sequencer.register_channel(chat_uri, chat_state, "chat")
        await self.sequencer.register_channel(
            session.annotations_uri, {"annotations": []}, "annotations"
        )
        self._sessions[uri] = session
        await self._resume_if_restored(session)
        if session.agent_session is None:
            await self._teardown(session)
            raise errors.AhpError(-32002, f"the agent for {uri} could not be started")
        await self._announce(session)
        return True

    async def close_session(self, uri: str) -> bool:
        """Dispose a session from the host's side, as `disposeSession` would.

        The counterpart of `open_session`, for when the conversation it mirrors
        has ended elsewhere. Returns whether there was such a session.
        """
        session = self._sessions.get(uri)
        if session is None:
            return False
        await self._teardown(session)
        return True

    def session_uris(self) -> list[str]:
        """Every session this host currently serves."""
        return list(self._sessions)

    async def _restore_one(self, stored: StoredSession) -> _Session | None:
        chat_uris = [
            uri
            for uri, state in stored.channels.items()
            if _reducer_for_restored(uri, state, stored.uri) == "chat"
        ]
        # The session's own `defaultChat` names the default; only a session
        # stored without one falls back to the first chat. The fallback alone
        # used to be the rule, and `_persist` writes chats from a set, so a
        # multi-chat session could come back with a different default chat --
        # moving every message addressed to "the session" to another tab.
        session_state = stored.channels.get(stored.uri)
        named = session_state.get("defaultChat") if isinstance(session_state, Mapping) else None
        chat_uri = named if named in chat_uris else (chat_uris[0] if chat_uris else None)
        if chat_uri is None:
            _log.warning("stored session %s has no chat channel; skipped", stored.uri)
            return None

        session = _Session(
            uri=stored.uri,
            chat_uri=chat_uri,
            provider_id=stored.provider,
            title=stored.title or "Restored Session",
            created_at=stored.created_at,
            resume_state=stored.resume_state,
            content=self._content_store(),
            principal=_stored_principal(stored.metadata),
        )
        session.guest_resume = {k: dict(v) for k, v in stored.guest_resume_states.items()}
        # Every open request the previous process had published is withdrawn:
        # the turn that asked is failed below, and a turn resumed later runs
        # with a fresh sink and asks afresh, so nothing can answer one any more.
        # Left in `inputNeeded`, it would hold the session at "input needed"
        # with nobody listening; dropped without a word, the user would never
        # learn what became of the approval they were about to give.
        active_turns: dict[str, str] = {}
        for uri in chat_uris:
            active = stored.channels[uri].get("activeTurn")
            if isinstance(active, Mapping) and isinstance(active.get("id"), str):
                active_turns[uri] = active["id"]
        withdrawn = restored_requests(
            stored.input_requests,
            session_state.get("inputNeeded") if isinstance(session_state, Mapping) else None,
            turns=active_turns,
        )
        withdrawn_by_chat: dict[str, list[RestoredInputRequest]] = {}
        for request in withdrawn:
            withdrawn_by_chat.setdefault(request.chat_uri, []).append(request)
        # The session's channel first, so its config (refreshed below) is there to
        # materialise the chats' against.
        restored_session: Mapping[str, Any] | None = None
        migrated = False
        for uri, state in sorted(stored.channels.items(), key=lambda item: item[0] != stored.uri):
            reducer = _reducer_for_restored(uri, state, stored.uri)
            restored_state = dict(state)
            if reducer == "chat":
                if not stored.chat_config_materialised:
                    # Written before chats stopped inheriting (upstream `c301d494`):
                    # the values were an overlay on the session's. Fix them once, so
                    # the chat keeps behaving as it did and never follows the
                    # session again; `_persist` then records that it was done.
                    materialised = materialise_chat_config(restored_state, restored_session)
                    if materialised is not None and materialised != restored_state.get("config"):
                        restored_state["config"] = materialised
                        migrated = True
                # A worker chat (`open_tool_chat`) is one only the provider opens: its
                # `tool` origin is never a client's (`_chat_origin` takes only fork and
                # sideChat), so the stored origin says which chats were the provider's.
                # Without this a restored session forgot them: `worker_chat` answered None
                # (`ReopensToolChats` says "also after a restart") and a client could start
                # turns on one as on any other chat.
                origin = restored_state.get("origin")
                worker = isinstance(origin, Mapping) and origin.get("kind") == "tool"
                if worker:
                    session.provider_chats.add(uri)
                # "In-progress turns SHOULD be considered failed." The partial
                # response is KEPT -- the user should see what the agent had
                # said before the crash -- but it is moved out of `activeTurn`
                # into a failed turn, because a turn nothing is running is not
                # active. Where the provider can resume turns the error says
                # so, and the user (or `_carry_on_after_restart`, for a
                # deliberate restart) can pick the turn up where it stopped.
                # The requests it was waiting on are named in a notice first.
                active = restored_state.get("activeTurn")
                if active is not None:
                    asked = withdrawn_by_chat.get(uri)
                    restored_state = _failed_by_restart(
                        restored_state,
                        active,
                        # A worker chat's turns are the provider's callbacks: nothing resumes
                        # them (`_resume_rejection`), so the failure does not offer it.
                        resumable=not worker and self._turn_is_resumable(stored, active),
                        notice=withdrawn_notice(asked) if asked else None,
                    )
                restored_state["turns"] = _turns_with_message_origins(restored_state.get("turns"))
                # "Hosts must reconcile the runtime's current inventory after
                # restoring a chat, rather than replaying historical work as
                # running." Absent means "no inventory published yet", which is
                # the truth until the provider -- resumed lazily -- says what
                # is actually still running.
                restored_state.pop("backgroundWork", None)
                # Canvases are runtime-only (their channels are never stored),
                # so a stored reference would point at nothing.
                restored_state.pop("canvases", None)
                # Changeset channels are never stored either: prune the links,
                # and a provider republishes what it still has.
                restored_state.pop("changesets", None)
                session.chat_uris.add(uri)
                # A chat on another agent says so itself (`ChatState.provider`); that is
                # the route, so nothing separate is stored (or can disagree).
                foreign = restored_state.get("provider")
                if isinstance(foreign, str) and foreign != stored.provider:
                    session.chat_providers[uri] = foreign
            elif reducer == "terminal":
                # Whatever was running died with the previous process: a
                # terminal stored mid-command comes back exited, with the
                # output it had -- exactly the retained state 1.0.0 asks for.
                if (restored_state.get("lifecycle") or {}).get("status") != "exited":
                    restored_state["lifecycle"] = {"status": "exited"}
                claim = claim_from_wire(restored_state.get("claim"))
                if not isinstance(claim, TerminalSessionClaim):
                    continue
                session.terminals[uri] = claim.chat
            elif uri == stored.uri:
                await self._refresh_config_schema(stored.provider, restored_state)
                self._forget_restored_clients(session, restored_state)
                restored_state.pop("changesets", None)
                restored_session = restored_state
            await self.sequencer.register_channel(uri, restored_state, reducer)

        for request in withdrawn:
            await self.sequencer.publish(
                stored.uri, {"type": "session/inputNeededRemoved", "id": request.id}
            )
            if request.chat_uri not in active_turns:
                # Its turn had already ended, so there is no turn to put the
                # notice in; the entry was stale, and only a log line says so.
                _log.warning(
                    "withdrew stale input request %s of %s: its turn was not running",
                    request.id,
                    stored.uri,
                )
        session.publisher = _Publisher(self, session, None)
        self._sessions[stored.uri] = session
        await self.sequencer.notify(
            ROOT_URI,
            "root/sessionAdded",
            {"channel": ROOT_URI, "summary": self._full_summary(session)},
        )
        session.published_summary = self._project_summary(session)
        if migrated or not stored.chat_config_materialised:
            await self._persist(session)
        return session

    @staticmethod
    def _forget_restored_clients(session: _Session, state: dict[str, Any]) -> None:
        """Empty a restored session's `activeClients`: no connection outlives the process.

        Every client the store lists was connected to the previous process, and
        a restart closed each of those connections. Left in state, they were
        handed to the agent as live (`FollowsActiveClients` on its first
        turn), and a turn resumed after the restart sent its first client tool
        call to a client that was gone -- a call nobody could ever answer, so
        it waited forever (measured with ahp-host-flow's fleet calls through a
        gateway). Emptied, the session looks as it would after each of those
        clients disconnected cleanly (`_retire_active_client`); a client that
        comes back joins again with `session/activeClientSet` and its tools.

        What they had published stays in `customizations`, as a disconnect
        leaves it; their ids are recorded as host-contributed, as they were
        when published, so a provider's republished tree does not drop them.
        """
        clients = state.get("activeClients")
        if not isinstance(clients, list) or not clients:
            return
        for client in clients:
            published = client.get("customizations") if isinstance(client, Mapping) else None
            for entry in published if isinstance(published, list) else []:
                if isinstance(entry, Mapping) and isinstance(entry.get("id"), str):
                    session.contributed_customizations.add(entry["id"])
        state["activeClients"] = []

    def _turn_is_resumable(self, stored: StoredSession, active: Any) -> bool:
        """Whether a turn found active in storage can be offered for resuming.

        The provider must be able to resume sessions at all -- the same
        benefit of the doubt `_resume_rejection` gives a restored session whose
        agent has not come back yet; if the agent returns without
        `ResumesTurns` the reopened turn fails again rather than hanging. And
        the turn must be one an agent ran: a `!command` turn was run by the
        host, and continuing it would hand the agent a shell line as a message.
        """
        provider = self.providers.get(stored.provider, self.provider)
        if not isinstance(provider, ResumableAgentProvider):
            return False
        message = active.get("message") if isinstance(active, Mapping) else None
        return self._terminal_command({"message": message}) is None

    async def _refresh_config_schema(self, provider_id: str, state: dict[str, Any]) -> None:
        """Describe a restored session's config as the provider does now.

        The schema is stored with the session, so a provider that has since
        made a property `sessionMutable` (or relabelled it) would otherwise
        never be believed for sessions that existed before. Only properties
        the session already has are updated; the values are kept.
        """
        config = state.get("config")
        provider = self._provider_named(provider_id)
        if not isinstance(provider, ConfiguresSessions) or not isinstance(config, Mapping):
            return
        schema = config.get("schema")
        if not isinstance(schema, Mapping):
            return
        properties = schema.get("properties")
        values = config.get("values")
        if not isinstance(properties, Mapping):
            return
        try:
            fresh = await provider.resolve_config(
                ConfigRequest(
                    provider=provider_id,
                    values=dict(values) if isinstance(values, Mapping) else {},
                )
            )
        except Exception:
            _log.exception("could not refresh the config schema of a restored session")
            return
        updated = {key: dict(fresh.properties.get(key, prop)) for key, prop in properties.items()}
        state["config"] = {**config, "schema": {**schema, "properties": updated}}

    async def _persist(self, session: _Session, *, immediate: bool = False) -> None:
        """Write a session's channels to the store, debounced.

        A resumable provider is asked for its resume state each time, so what
        is stored is what it would need *now* -- its own session id once the
        first turn has minted one, a mode changed mid-session.

        The open requests are written from the pending registry (which turn,
        which tool call); `inputNeeded` in the session state is what clients
        were shown. Restore withdraws every one, naming it (`core/restart.py`).

        A no-op once `aclose` has written every session: what shutdown does
        after that (cancelling turns, retracting their requests) is the
        process stopping, not the session changing, and must not overwrite the
        state the next process needs.

        ``immediate`` writes now instead of debounced, and does not swallow a
        failure: a redaction must reach disk before it is reported done, and an
        operator has to learn when it did not.
        """
        if self._closing:
            return
        provider = self._provider_of(session)
        if isinstance(provider, ResumableAgentProvider) and session.agent_session is not None:
            try:
                captured = await provider.resume_state_of(session.agent_session)
            except Exception:
                _log.exception("resume_state_of failed for %s", session.uri)
            else:
                if captured is not None:
                    session.resume_state = dict(captured)
        for guest_provider, guest in session.guests.items():
            guest_home = self.providers.get(guest_provider)
            if not isinstance(guest_home, ResumableAgentProvider):
                continue
            try:
                guest_state = await guest_home.resume_state_of(guest)
            except Exception:
                _log.exception(
                    "resume_state_of failed for a %s guest of %s", guest_provider, session.uri
                )
            else:
                if guest_state is not None:
                    session.guest_resume[guest_provider] = dict(guest_state)
        channels: dict[str, Mapping[str, Any]] = {}
        for uri in [session.uri, session.annotations_uri, *session.chat_uris, *session.terminals]:
            state = self.sequencer.state_of(uri)
            if isinstance(state, Mapping):
                channels[uri] = dict(state)
        stored = StoredSession(
            uri=session.uri,
            provider=session.provider_id,
            created_at=session.created_at,
            channels=channels,
            title=session.title,
            resume_state=session.resume_state,
            input_requests=[
                {
                    "id": r.id,
                    "kind": r.kind,
                    "chat": r.channel,
                    "turnId": r.turn_id,
                    **({"key": r.key} if r.key is not None else {}),
                }
                for r in self.pending.in_channels(session.chat_uris)
                if r.channel is not None and r.turn_id is not None
            ],
            # The embedder's, asked for at write time rather than
            # cached: a policy that re-keys ownership between the
            # session starting and this write should not persist a
            # stale answer.
            metadata=self._persisted_metadata(session),
            interrupted_by_restart=tuple(sorted(session.interrupted)),
            chat_config_materialised=True,
            # Only guests that still have a chat to run: a stale state is dropped.
            guest_resume_states={
                provider: state
                for provider, state in session.guest_resume.items()
                if provider in set(session.chat_providers.values())
            },
        )
        if immediate:
            await self.store.save(stored)
            return
        with contextlib.suppress(Exception):
            await self.store.save_soon(stored)

    def _content_store(self) -> ContentStore:
        """A session's content store, bounded as the embedder asked."""
        return ContentStore(max_bytes=self.max_content_bytes)

    def _provider_named(self, provider_id: Any) -> AgentProvider:
        """The provider a request names, or the default when it names none.

        A named id no agent here answers to falls back to the default too: the
        commands that take `provider` (config resolution, completions) answer
        for *some* agent rather than failing, which is what a single-agent host
        always did. `createSession`, which must not serve a session with an
        agent the client did not ask for, checks the id itself.
        """
        if isinstance(provider_id, str):
            return self.providers.get(provider_id, self.provider)
        return self.provider

    def _provider_of(self, session: _Session) -> AgentProvider:
        """The agent serving *session*: its own, or the default if gone."""
        return self.providers.get(session.provider_id, self.provider)

    def _provider_of_channel(self, channel: str) -> AgentProvider:
        """The agent serving the session that owns *channel* (session or chat)."""
        session = self._sessions.get(channel)
        if session is None:
            session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
            if session is not None:
                return self._provider_of_chat(session, channel)
        return self._provider_of(session) if session is not None else self.provider

    @staticmethod
    def _agent_wire(provider: AgentProvider) -> dict[str, Any]:
        """`provider.agent` on the wire, minus what the provider cannot honour.

        A model advertises ``x-modelResponses`` only when its provider
        implements `RunsModelResponses`: a client that sees the key sends
        `x-createModelResponse`, and a provider that cannot serve it would
        leave that call unanswered.
        """
        wire = provider.agent.to_wire()
        if not isinstance(provider, RunsModelResponses):
            for model in wire["models"]:
                meta = model.get("_meta")
                if isinstance(meta, Mapping) and MODEL_RESPONSES_META_KEY in meta:
                    model["_meta"] = {
                        k: v for k, v in meta.items() if k != MODEL_RESPONSES_META_KEY
                    }
                    if not model["_meta"]:
                        del model["_meta"]
        return wire

    async def _ensure_root(self) -> None:
        if not self._root_ready:
            root_state: dict[str, Any] = {
                "agents": [self._agent_wire(each) for each in self.providers.values()],
                "activeSessions": 0,
            }
            if self.root_config is not None:
                root_state["config"] = self.root_config.to_wire()
            await self.sequencer.register_channel(ROOT_URI, root_state, "root")
            self._root_ready = True
            # After the channel exists, so a provider that already knows better
            # can say so straight away and be published.
            for provider_id, each in self.providers.items():
                if isinstance(each, UpdatesAgentInfo):
                    try:
                        await each.attach_agent_updates(self.refresh_agents)
                    except Exception:
                        _log.exception("attach_agent_updates failed for %s", provider_id)
        await self._ensure_automations()

    def completion_triggers(self) -> tuple[str, ...]:
        """The `completionTriggerCharacters` this host advertises.

        Nothing unless some provider is `Completes`. Then the embedder's
        `completion_trigger_characters` when it gave one -- it wins outright,
        an empty one included -- else every `Completes` provider's
        `DeclaresCompletionTriggers` declaration, in provider order, each
        character once. Without the provider half, a host built with no
        argument -- `ahp-node` among them -- advertised none, and no
        provider's completions were ever requested.
        """
        completing = [each for each in self.providers.values() if isinstance(each, Completes)]
        if not completing:
            return ()
        if self.completion_trigger_characters is not None:
            return self.completion_trigger_characters
        merged: dict[str, None] = {}
        for each in completing:
            if not isinstance(each, DeclaresCompletionTriggers):
                continue
            try:
                declared = each.completion_trigger_characters
            except Exception:
                _log.exception("completion_trigger_characters failed")
                continue
            for character in declared if isinstance(declared, Sequence) else ():
                if isinstance(character, str) and character:
                    merged.setdefault(character, None)
        return tuple(merged)

    async def refresh_agents(self) -> bool:
        """Re-read every provider's `AgentInfo`; publish `root/agentsChanged` if it moved.

        `RootState.agents` was computed once, when the root channel was built,
        so an agent that discovered its models late -- start-up discovery that
        failed, models reported per session -- left the picker empty for the
        life of the host. A provider that is `UpdatesAgentInfo` is handed this
        method; an embedder may call it directly too.

        Emitted only when the wire value differs, compared as canonical JSON
        rather than with `==` (which would equate `True` and `1`), so a
        provider can call it as often as it likes. Returns whether it emitted.
        Refuses -- publishing nothing -- if a provider's id changed: the id
        keys every session the agent serves, and `createSession.provider` is
        checked against the ids the host started with.
        """
        if not self._root_ready:
            # The root channel reads `agent` when it is built, so nothing is lost.
            return False
        agents: list[dict[str, Any]] = []
        for provider_id, each in self.providers.items():
            info = each.agent
            if info.provider != provider_id:
                _log.error(
                    "provider %r now reports the id %r; an agent's id cannot change",
                    provider_id,
                    info.provider,
                )
                return False
            agents.append(self._agent_wire(each))
        state = self.sequencer.state_of(ROOT_URI)
        published = state.get("agents") if isinstance(state, Mapping) else None
        if json.dumps(published, sort_keys=True) == json.dumps(agents, sort_keys=True):
            return False
        await self.sequencer.publish(ROOT_URI, {"type": "root/agentsChanged", "agents": agents})
        return True

    async def serve(
        self,
        transport: Transport,
        *,
        peer: str | None = None,
        headers: Mapping[str, str] | None = None,
        token: str | None = None,
    ) -> None:
        """Drive one client connection until its transport closes.

        `headers` and `token` are whatever the transport learned while admitting
        the peer, passed through untouched so `Policy.authorize_connection` has
        something to decide with. The usual shape for a non-loopback deployment
        is a reverse proxy that authenticates the person and forwards the
        resulting principal as a header on the upgrade; without this, that
        evidence exists at the handshake and is destroyed one call before the
        only place it is useful.

        The library assigns no meaning to any header. A forwarded header is
        evidence only if the socket cannot be reached except through the proxy
        that set it -- which is the embedder's problem, and saying so is better
        than a hook that quietly implies otherwise.
        """
        await self._ensure_root()
        connection = Connection(
            transport,
            peer=peer,
            headers=headers,
            token=token,
            wire_log=self.wire_log,
            outbox_limit=self.outbox_limit,
        )
        connection.start_writer()
        self._connections.add(connection)
        pending: set[asyncio.Task[None]] = set()
        try:
            while True:
                message = await transport.receive()
                if message is None:
                    return
                if self.wire_log is not None:
                    self.wire_log.record("c2s", message, connection.client_id or "?")
                # `method` FIRST, and the order is not free-form: a request
                # carries BOTH `method` and `id`, so testing `id` first routes
                # every request into the response path -- which now matters,
                # because the loop is full-duplex and responses arrive here too.
                if "method" not in message:
                    # Either a response to something this host asked for, or a
                    # frame nobody can act on. `resolve` completes the future
                    # inline: it does nothing else, and the method that was
                    # waiting resumes on its own task.
                    if not self.outbound.resolve(message, connection):
                        # There is no reply that could carry the problem, and it
                        # must not end the read loop -- invariant 17 covers
                        # responses as much as notifications.
                        _log.debug("dropping unmatched response frame")
                    continue
                if "id" in message:
                    # Requests run as tasks so a slow one cannot block the next
                    # message on this connection.
                    task = asyncio.create_task(self._handle_request(connection, message))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
                    continue
                # Notifications are handled inline, preserving per-channel
                # arrival order for `dispatchAction`. A notification has no
                # response, so a fault has nowhere to go -- and letting it
                # escape would end the read loop, dropping a connection over one
                # bad frame from an untrusted peer.
                try:
                    await self._handle_notification(connection, message)
                except Exception:
                    _log.exception("notification handler failed: %s", message.get("method"))
        finally:
            # Before cancelling the tasks: a waiter that handles the error gets
            # a real `AhpError` rather than a bare `CancelledError`. Also the
            # registry holds a strong reference to the connection until this
            # runs, which is the other reason it belongs here.
            self.outbound.fail_connection(connection, "transport closed")
            for task in list(pending):
                task.cancel()
            await self.sequencer.unsubscribe_all(connection)
            await self._model_responses.release_connection(connection)
            # Kept for a grace period, not released: "the host MAY keep a search
            # ... so that a client can resume it with `reconnect` or `subscribe`".
            self._searches.connection_lost(self._search_owner(connection))
            await self._release_watches(connection)
            self._connections.discard(connection)
            if connection.overflowed:
                self._outbox_overflows += 1
            await self._retire_active_client(connection)
            await connection.close()

    # ─── dispatch ────────────────────────────────────────────────────────

    async def _handle_request(self, connection: Connection, message: Mapping[str, Any]) -> None:
        request_id = message["id"]
        method = message["method"]
        params = message.get("params") or {}
        try:
            result = await self._dispatch(connection, method, params)
        except errors.AhpError as exc:
            connection.enqueue({"jsonrpc": "2.0", "id": request_id, "error": exc.to_json()})
            return
        except Exception as exc:
            connection.enqueue(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": errors.internal_error(f"{type(exc).__name__}: {exc}").to_json(),
                }
            )
            return
        connection.enqueue({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _dispatch(
        self, connection: Connection, method: str, params: Mapping[str, Any]
    ) -> Any:
        if method == "initialize":
            return await self._initialize(connection, params)
        if method == "ping":
            # "the server MUST respond regardless of whether the client has
            # completed `initialize` or holds any subscriptions"
            # (docs/specification/transport.md, Keep-Alive). A ping is how a
            # client keeps an idle-timeout intermediary from closing the socket,
            # so it cannot be gated on anything.
            return None
        if method == "reconnect":
            # A valid FIRST request: it re-establishes a connection that dropped,
            # so there is no prior `initialize` on *this* transport. VS Code
            # opens with `reconnect` whenever it has a remembered serverSeq and
            # subscription set, and does not fall back to `initialize` if we
            # refuse -- it just retries, forever.
            return await self._reconnect(connection, params)
        if not connection.initialized:
            raise errors.invalid_params("initialize must be the first request")
        if method == "subscribe":
            return await self._subscribe(connection, params)
        if method == "listSessions":
            return await self._list_sessions(connection, params)
        if method == "createSession":
            return await self._create_session(connection, params)
        if method == "disposeSession":
            return await self._dispose_session(connection, params)
        if method == "fetchTurns":
            return await self._fetch_turns(connection, params)
        if method == "fetchDeferredTurns":
            return self._fetch_deferred_turns(connection, params)
        if method == "createSearch":
            return await self._create_search(connection, params)
        if method == "createTerminal":
            return await self._create_terminal(connection, params)
        if method == "disposeTerminal":
            return await self._dispose_terminal(connection, params)
        if method == "authenticate":
            return await self._authenticate(connection, params)
        if method == "completions":
            return await self._completions(connection, params)
        if method == "createChat":
            return await self._create_chat(connection, params)
        if method == "disposeChat":
            return await self._dispose_chat(connection, params)
        if method == "moveChat":
            return await self._move_chat(connection, params)
        if method == "createTcpConnection":
            # Experimental (1.1.0), and only for a host that advertises
            # `InitializeResult.tcpConnections`, which this one never does. A
            # client sending it anyway is refused the way the spec refuses a
            # destination: "the client is not allowed to connect".
            raise errors.AhpError(
                AHP_ERROR_CODES["PermissionDenied"], "This host does not open TCP connections"
            )
        if method == "invokeChangesetOperation":
            return await self._invoke_changeset_operation(connection, params)
        if method == "createResourceWatch":
            return await self._create_resource_watch(connection, params)
        if method in _RESOURCE_METHODS:
            return await self._resource(connection, method, params)
        if method in _RESOURCE_WRITE_METHODS:
            return await self._resource_write(connection, method, params)
        if method == "resolveSessionConfig":
            return await self._resolve_session_config(params)
        if method == "sessionConfigCompletions":
            return await self._session_config_completions(params)
        if method == "listAutomationTriggerDefinitions":
            self._require_automations()
            # Event trigger types are host-defined, and this host defines none.
            # Schedule triggers "are protocol-defined and therefore do not
            # appear in this result".
            return {"items": []}
        if method == "runAutomation":
            return await self._run_automation(connection, params)
        if method == "fetchAutomationRuns":
            return await self._fetch_automation_runs(connection, params)
        if method == "validateAutomation":
            return self._validate_automation(connection, params)
        if method == CREATE_MODEL_RESPONSE_METHOD:
            # An extension command, not a core one: a host with no provider that
            # implements `RunsModelResponses` does not have the extension, and
            # `MethodNotFound` is how the extension's spec says to decline it.
            return await self._create_model_response(connection, params)
        if method == SHARE_SESSION_METHOD and self._sharing is not None:
            return self._share_session(connection, params)
        if method == SESSION_GRANTS_METHOD and self._sharing is not None:
            return self._session_grants(connection, params)
        if method == QUOTA_LIST_METHOD and self._quotas.sources:
            return {
                "sources": [
                    {"id": source, "label": source}
                    for source in self._quotas.sources
                    if self._may_read_quota(connection, source)
                ]
            }
        if method == QUOTA_READ_METHOD and self._quotas.sources:
            source = quota_source_id(params)
            if source not in self._quotas.sources or not self._may_read_quota(connection, source):
                raise errors.AhpError(AHP_ERROR_CODES["NotFound"], "Quota source not found")
            return await self._quotas.read(source)
        raise errors.method_not_found(method)

    def _may_read_quota(self, connection: Connection, source: str) -> bool:
        hook = getattr(self.policy, "may_read_quota", None)
        if not callable(hook):
            return False
        try:
            return hook(connection.info, source) is True
        except Exception:
            _log.warning("policy.may_read_quota failed; refusing")
            return False

    async def _handle_notification(
        self, connection: Connection, message: Mapping[str, Any]
    ) -> None:
        method = message["method"]
        params = message.get("params") or {}
        if method == "unsubscribe":
            channel = params.get("channel")
            if isinstance(channel, str):
                channel = canonical_channel(channel)
                if is_model_response_uri(channel) and not self._model_responses.knows(channel):
                    # Notifications run inline and requests as tasks, so an
                    # `unsubscribe` pipelined behind its `x-createModelResponse`
                    # can get here first. One turn of the loop lets the command's
                    # task (queued earlier) reserve the URI, which is what the
                    # spec's "in order against that reservation" needs.
                    await asyncio.sleep(0)
                await self._model_responses.release(channel, connection)
                await self.sequencer.unsubscribe(connection, channel)
                # "When the last subscriber unsubscribes, the host stops the
                # search and releases the channel."
                await self._searches.unsubscribed(self._search_owner(connection), channel)
        elif method == "dispatchAction":
            await self._dispatch_action(connection, params)
        # Unknown notifications are ignored, per the additive-change guarantee.

    # ─── commands ────────────────────────────────────────────────────────

    async def _initialize(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        offered = params.get("protocolVersions")
        # The element check is not pedantry: `negotiate` hands every entry to
        # `re.match`, so one non-string in a peer-controlled array became
        # -32603 "TypeError: expected string or bytes-like object, got 'int'" --
        # the host blaming itself, and leaking a Python type name, for a
        # schema-invalid request. `protocolVersions` is `array of string`.
        if (
            not isinstance(offered, list)
            or not offered
            or not all(isinstance(version, str) for version in offered)
        ):
            raise errors.invalid_params("protocolVersions must be a non-empty array of strings")

        try:
            chosen = negotiate(offered, self.supported_versions)
        except InvalidProtocolVersionError as error:
            # Spec 1.0.0: a malformed offer is reported explicitly, not
            # skipped -- `["1.0", "1.0.0"]` is refused even though one entry
            # would do. The client's request is at fault, so -32602.
            raise errors.invalid_params(str(error)) from None
        if chosen is None:
            # MUST refuse rather than proceed. No client verifies this for us.
            # The shared emitter writes the schema's `supportedVersions`; the
            # local workaround this replaced existed only while it did not.
            raise errors.unsupported_protocol_version(self.supported_versions)

        connection.client_id = _connection_identity(params.get("clientId"))
        connection.protocol_version = chosen
        connection.extensions = extensions_of(params)
        connection.ext_prefixes = client_ext_prefixes(params)

        if not self.policy.authorize_connection(connection.info):
            self._audit("connection.refused", connection, allowed=False)
            raise errors.AhpError(-32009, "Connection refused by policy")

        connection.initialized = True
        if connection.client_id:
            # Remembered so a later `reconnect` on this id can be told apart
            # from one asserting an id this host has never seen.
            self._known_clients.add(connection.client_id)
        self._audit("connection.admitted", connection, detail={"protocolVersion": chosen})

        snapshots: list[dict[str, Any]] = []
        for uri in params.get("initialSubscriptions") or []:
            if not isinstance(uri, str):
                continue
            canonical = canonical_channel(uri)
            if not self._may_observe(connection, canonical):
                continue
            snapshot = await self.sequencer.subscribe(connection, canonical)
            if snapshot is not None:
                # A URI-equivalent spelling is echoed back as the client sent it.
                snapshots.append({**snapshot, "resource": uri})

        # `snapshots` is ALWAYS an array. MultiHostClient calls .find() on it
        # with no guard, so omitting it puts the client in an endless reconnect
        # loop rather than surfacing an error.
        result: dict[str, Any] = {
            "protocolVersion": chosen,
            "serverSeq": self.sequencer.server_seq,
            "serverInfo": self.info.to_wire(),
            "snapshots": snapshots,
        }
        # `InitializeResult._meta` is the schema's slot for namespaced host
        # capabilities; a stock client ignores keys it does not know.
        result["_meta"] = {REDACTION_CAPABILITY: {}, AGENT_UPDATES_CAPABILITY: {}}
        if any(self._may_read_quota(connection, source) for source in self._quotas.sources):
            result["_meta"][QUOTA_CAPABILITY] = {}
        if self._sharing is not None:
            result["_meta"][SESSION_SHARING_CAPABILITY] = True
        if self.fonts:
            # "ahp-py/fonts" (`ahp_protocol.ext.fonts`): display fonts a client
            # may download and register for the codepoint ranges they name.
            # Offer, never requirement: a client applies a declared font only
            # to those ranges, so an unwanted font can only render what it was
            # declared for.
            result["_meta"][FONTS_META_KEY] = list(self.fonts)
        # "A host that supports search includes `search` in the `initialize`
        # result", listing only the kinds it can serve: file targets need a
        # served directory.
        result["search"] = {"targets": self._searches.targets()}
        if self.telemetry:
            result["telemetry"] = dict(self.telemetry)
        if self.default_directory is not None:
            result["defaultDirectory"] = self.default_directory
        if self.multiple_chat_providers:
            # "Presence means clients may send `createChat.provider`."
            result["multipleChatProviders"] = {}
        triggers = self.completion_triggers()
        if triggers:
            # Without this the `completions` command is fully implemented and
            # never called: the client only issues it for a character the host
            # named, so an unadvertised trigger means the picker never opens.
            # Note the client caches these at content-provider registration and
            # does NOT re-read them on reconnect -- changing them needs a
            # window reload, not just a host restart.
            result["completionTriggerCharacters"] = list(triggers)
        if self._advertised_prefix():
            # "Absence means the host does not support command prefixes."
            # Advertised only behind a real backend: with the refusing default,
            # `!ls` would render as a terminal request this host then declines,
            # turning a working input into a dead end.
            result["terminalCommandPrefix"] = TERMINAL_COMMAND_PREFIX
        if self.automations is not None:
            # "Presence means clients may subscribe to `ahp-automations://`."
            # No `minIntervalMinutes`: the cron grammar's one-minute resolution
            # is the only limit, and an embedder who wants a floor can refuse
            # in `Policy.may_dispatch`.
            result["automations"] = {
                "create": {},
                "schedules": {},
                "runCancellation": {},
                "runHistoryLimit": self.automation_history,
                # 1.2.0 (unreleased): `kind: "oneTime"` triggers fire once at
                # `runAt` (`automations.due_occurrences`), and runs may continue
                # the previous run's session or send to one chat.
                "oneTime": {},
                "targets": {"previousSession": {}, "chat": {}},
                # 1.2.0 (unreleased): `validateAutomation` runs the checks
                # `automation/createRequested` and `automation/updateRequested`
                # would, and saves nothing (`_validate_automation`).
                "validate": {},
                # 1.0.0: the host captures the template's client plugins when
                # a definition is saved (`plugin_copies.py`).
                "customizations": {},
            }
            # This host schedules and runs automations itself (`_schedule_loop`),
            # so it says so to clients that ask for that before they will use
            # the catalogue (`ahp_protocol.ext.client_meta`).
            result["_meta"][AUTONOMOUS_AUTOMATIONS_META_KEY] = True
        return result

    def _search_owner(self, connection: Connection) -> SearchOwner:
        """Who owns the searches *connection* creates: its client and its principal."""
        return SearchOwner(connection.client_id, self._principal_of(connection), connection.info)

    async def _create_search(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """`createSearch`: validate the query, reserve the channel, return `{}`.

        Everything up to the reservation is synchronous (no `await`), so two
        pipelined requests on a connection are admitted in the order they
        arrived. The search itself starts when its owner subscribes.
        """
        channel = params.get("channel")
        query = params.get("query")
        if not isinstance(channel, str) or not channel:
            raise errors.invalid_params("channel must be a non-empty string")
        if not isinstance(query, Mapping):
            raise errors.invalid_params("query must be an object")
        channel = canonical_channel(channel)
        search = self._searches.reserve(self._search_owner(connection), channel)
        # Registered with the policy BEFORE `open` awaits: a subscribe pipelined
        # behind this command is admitted by `may_see_channel` while `open` is
        # still running, and a policy that tracks owners must already know the
        # URI (`TracksChannels.channel_created` precedes the first subscribe).
        # A later release drops it through `on_release`; a refusal does not
        # release, so it is dropped here.
        self._channel_created(connection, channel)
        try:
            await self._searches.open(search, query)
        except BaseException:
            self._channel_dropped(channel)
            raise
        return {}

    def _runs_model_responses(self) -> bool:
        return any(isinstance(each, RunsModelResponses) for each in self.providers.values())

    async def _create_model_response(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """`x-createModelResponse`: validate, reserve the channel, return `{}`.

        Everything up to the reservation is synchronous (no `await`), so two
        pipelined requests on a connection are admitted in the order they
        arrived. The model call itself starts when the creator subscribes.
        """
        if not self._runs_model_responses():
            raise errors.method_not_found(CREATE_MODEL_RESPONSE_METHOD)
        channel = params.get("channel")
        if not isinstance(channel, str) or not channel:
            raise errors.invalid_params("channel must be a non-empty string")
        channel = canonical_channel(channel)
        if not is_model_response_uri(channel):
            raise errors.invalid_params("channel must be an x-model-response: URI")
        response = self._model_responses.reserve(connection, channel)
        try:
            request = self._model_response_request(connection, channel, params)
            provider = self.providers[request.provider]
            assert isinstance(provider, RunsModelResponses)
        except errors.AhpError as exc:
            self._model_responses.fail_reservation(response, exc)
            raise
        await self._model_responses.open(response, provider, request)
        return {}

    def _model_response_request(
        self, connection: Connection, channel: str, params: Mapping[str, Any]
    ) -> ModelResponseRequest:
        problems = validate_create_params(params)
        if problems:
            raise errors.invalid_params("; ".join(problems))
        provider_id = params["provider"]
        provider = self.providers.get(provider_id)
        if provider is None:
            raise errors.provider_not_found(provider_id)
        model_id = params["model"]["id"]
        model = next(
            (m for m in self._agent_wire(provider)["models"] if m.get("id") == model_id), None
        )
        if model is None or not supports_model_responses(model):
            raise errors.invalid_params(f"model {model_id!r} does not support model responses")
        if not isinstance(provider, RunsModelResponses):  # pragma: no cover - _agent_wire strips
            raise errors.invalid_params(f"model {model_id!r} does not support model responses")
        verdict: Any = True
        hook = getattr(self.policy, "may_create_model_response", None)
        if callable(hook):
            try:
                verdict = hook(connection.info, params)
            except Exception:
                _log.warning("policy.may_create_model_response failed; refusing", exc_info=True)
                verdict = False
        if model.get("policyState") == "disabled" or not verdict:
            self._audit("model_response.refused", connection, channel=channel, allowed=False)
            raise errors.AhpError(
                -32009,
                policy_mod.reason_or(verdict, "Not permitted to create a model response"),
            )
        if model.get("supportsVision") is not True and any(
            isinstance(part, Mapping)
            and part.get("kind") == "data"
            and str(part.get("contentType", "")).startswith("image/")
            for message in params["messages"]
            for part in message.get("parts", [])
        ):
            raise errors.invalid_params(f"model {model_id!r} does not accept images")
        requester = params.get("requester")
        return ModelResponseRequest(
            provider=provider_id,
            channel=channel,
            model=dict(params["model"]),
            messages=list(params["messages"]),
            tools=list(params.get("tools") or ()),
            tool_mode=params.get("toolMode", "auto"),
            max_output_tokens=params.get("maxOutputTokens"),
            requester=dict(requester) if isinstance(requester, Mapping) else None,
            principal=self._principal_of(connection),
        )

    async def _subscribe(self, connection: Connection, params: Mapping[str, Any]) -> dict[str, Any]:
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        requested = channel
        channel = canonical_channel(channel)
        if self._model_responses.knows(channel) or (
            is_model_response_uri(channel) and self._runs_model_responses()
        ):
            # Private to its creator: ownership, not `may_see_channel`, decides.
            # An unreserved URI waits briefly for the command that names it.
            own = await self._model_responses.subscribe(connection, channel)
            return {"snapshot": {**own, "resource": requested}}
        if self._searches.knows(channel):
            # Private to its creator, and gone once released ("`subscribe` fails").
            if not self.policy.may_see_channel(connection.info, channel):
                raise errors.AhpError(-32009, f"Not permitted to observe {requested}")
            own = await self._searches.subscribe(
                connection, self._search_owner(connection), channel
            )
            return {"snapshot": {**own, "resource": requested}}
        if not self._may_observe(connection, channel):
            raise errors.AhpError(-32009, f"Not permitted to observe {requested}")
        snapshot = await self.sequencer.subscribe(connection, channel)
        self._note_open_meta(connection, channel, params)
        if snapshot is not None:
            # A URI-equivalent spelling is echoed back as the client sent it.
            snapshot = {**snapshot, "resource": requested}
        # A stateless or unknown channel yields `{}` -- the shape the spec gives
        # for channels that carry no snapshot.
        return {"snapshot": snapshot} if snapshot is not None else {}

    def _note_open_meta(
        self, connection: Connection, channel: str, params: Mapping[str, Any]
    ) -> None:
        """Keep a subscriber's ``_meta`` for the agent's next resume (`AgentSessionContext.meta`).

        Only from a connection that could drive the session: one the policy lets cancel a
        turn on it, and that is a client of its owner (any, when the session has no
        principal). A viewer's ``_meta`` must never reach an agent another user is
        driving, so a subscribe from anyone else leaves what is kept alone. The latest
        qualifying subscribe wins; a subscribe with no ``_meta`` clears nothing.
        """
        meta = _meta_of(params)
        session = self._sessions.get(channel)
        if meta is None or session is None:
            return
        if not self.policy.may_dispatch(connection.info, channel, {"type": "chat/turnCancelled"}):
            return
        if session.principal is not None and self._principal_of(connection) != session.principal:
            return
        session.open_meta = meta

    # ─── session summaries ───────────────────────────────────────────────
    #
    # The root channel's catalogue and the session channel's state are two views
    # of the same thing -- `SessionState` inlines every `SessionMetadata` field
    # -- and the spec makes keeping them in sync the host's job: "the host keeps
    # the two in sync via `root/sessionSummaryChanged`".
    #
    # So rather than enumerate the actions that mutate a summary field, the host
    # projects the session channel's state after every publish and emits the
    # difference. That is automatically right for actions we do not emit yet, and
    # it cannot drift when a new one is added.

    def _project_summary(self, session: _Session) -> dict[str, Any]:
        """The mutable half of the session's `SessionSummary`, derived from state."""
        state = self.sequencer.state_of(session.uri)
        summary: dict[str, Any] = {}
        if isinstance(state, Mapping):
            summary = {key: state[key] for key in _SUMMARY_FIELDS if key in state}
            # Derived from the directories rather than stored, so it cannot
            # disagree with them: it follows a directory added later, a
            # restart, and a fork (which inherits its source's directories).
            meta = dict(summary["_meta"]) if isinstance(summary.get("_meta"), Mapping) else {}
            meta.pop(WORKSPACELESS_META_KEY, None)
            directories = state.get("workingDirectories")
            if not (isinstance(directories, list) and directories):
                meta[WORKSPACELESS_META_KEY] = True
            if meta or "_meta" in session.published_summary:
                # An empty `_meta` is still sent when one was announced before:
                # `changes` replaces the value, and is the only way to retract.
                summary["_meta"] = meta
        if session.changes is not None:
            # Summary-only, and so read from the session rather than from the
            # channel: `SessionSummary` declares `changes`, `SessionState` does
            # not.
            summary["changes"] = session.changes

        # Aggregation across chats, spelled out because upstream states it as
        # producer SHOULDs rather than as a reducer, so nothing enforces it:
        #
        #   status:     activity bits from the DEFAULT chat, but PROMOTE from
        #               ANY chat that needs input, errored, or is working. The
        #               promotion is the whole point -- it is what makes a
        #               worker chat visible in a session list that only ever
        #               renders the default one.
        #   activity:   the default chat's, or the highest-ranked promotion's.
        #   modifiedAt: the max across every chat.
        #
        # Session-scoped flag bits (IsRead, IsArchived) stay with the session
        # and are never overwritten by a chat.
        session_flags = summary.get("status", _STATUS_IDLE)
        flags = session_flags if isinstance(session_flags, int) else _STATUS_IDLE
        activity_bits = 0
        promoted_from: Mapping[str, Any] | None = None
        promoted_rank = 0
        modified = session.created_at

        for chat_uri in [session.chat_uri, *sorted(session.chat_uris - {session.chat_uri})]:
            chat = self.sequencer.state_of(chat_uri)
            if not isinstance(chat, Mapping):
                continue
            status = chat.get("status")
            if isinstance(status, int):
                bits = status & SessionStatus.ACTIVITY_MASK
                if chat_uri == session.chat_uri:
                    activity_bits = bits
                rank = _promotion_rank(bits)
                if rank:
                    activity_bits |= bits
                    # By RANK, not by iteration order: the chats after the
                    # default are walked in URI order, so first-wins would hand
                    # the activity string to whichever chat happened to sort
                    # earliest. A chat waiting on a human outranks one that is
                    # merely busy.
                    if chat_uri != session.chat_uri and rank > promoted_rank:
                        promoted_from, promoted_rank = chat, rank
            when = chat.get("modifiedAt")
            if isinstance(when, str):
                modified = max(modified, when)

        # A promotion means something is happening, so `Idle` cannot also be
        # true. Without this a session whose default chat is idle and whose side
        # chat is working reports `Idle | InProgress`, and a client testing
        # either bit is right either way.
        if activity_bits & ~SessionStatus.IDLE:
            activity_bits &= ~SessionStatus.IDLE

        summary["status"] = session_status_flags(
            (flags & ~SessionStatus.ACTIVITY_MASK) | activity_bits
        )
        summary["modifiedAt"] = modified
        if promoted_from is not None:
            # "mirror the activity string ... of the chat currently driving the
            # promoted status bits when a non-default chat wins".
            borrowed = promoted_from.get("activity")
            if isinstance(borrowed, str):
                summary["activity"] = borrowed

        # `SessionSummary.chats` and `defaultChat` (1.0.0): the ordered chat
        # catalogue, compact, so a session list can show every chat -- and
        # its read, archived and activity bits -- without a subscription.
        # Projected from `SessionState.chats`, which `_mirror_chats` has just
        # brought up to date and whose order is the authoritative one.
        if isinstance(state, Mapping) and isinstance(state.get("chats"), list):
            summary["chats"] = [
                {key: entry[key] for key in _COMPACT_CHAT_FIELDS if entry.get(key) is not None}
                for entry in state["chats"]
                if isinstance(entry, Mapping) and isinstance(entry.get("resource"), str)
            ]
        summary["defaultChat"] = session.chat_uri

        # `SessionSummary.annotations` lets badge UI render counts "without
        # subscribing to the channel itself", so it is derived here rather than
        # left to a producer to remember. Absent would mean "this session
        # exposes no annotations channel", which is no longer true.
        annotations = self.sequencer.state_of(session.annotations_uri)
        if isinstance(annotations, Mapping):
            entries = annotations.get("annotations")
            entries = entries if isinstance(entries, list) else []
            summary["annotations"] = {
                "resource": session.annotations_uri,
                "annotationCount": len(entries),
                "entryCount": sum(
                    len(e["entries"])
                    for e in entries
                    if isinstance(e, Mapping) and isinstance(e.get("entries"), list)
                ),
            }
        return summary

    def _full_summary(self, session: _Session) -> dict[str, Any]:
        """Identity fields plus the projection. What `listSessions` returns."""
        summary: dict[str, Any] = {
            "resource": session.uri,
            "provider": session.provider_id,
            "createdAt": session.created_at,
            **self._project_summary(session),
        }
        state = self.sequencer.state_of(session.uri)
        if isinstance(state, Mapping) and isinstance(state.get("origin"), Mapping):
            # Identity, like `createdAt`: set once at creation and never in a
            # change set. `SessionSummary.origin` is how a session list shows
            # which rows an automation made.
            summary["origin"] = dict(state["origin"])
        return summary

    async def _mirror_summary(self, session: _Session) -> None:
        """Emit `root/sessionSummaryChanged` for whatever actually changed.

        "Only fields present in `changes` have new values; omitted fields are
        unchanged on the client's cached summary." Sending nothing when nothing
        changed matters: the client caches a session list and a no-op
        notification per streamed delta would be a notification per token.

        **A field this notification has set can never be un-set.** The diff runs
        over `current` only, because there is nothing to run it over: omitting a
        key means "unchanged", `SessionSummaryChangedParams.changes` types every
        field as its own non-null type (`"activity": {"type": "string"}`,
        `notifications.schema.json`) so `null` is a schema violation, and unlike
        the chat catalogue's `session/chatAdded` the root channel has no
        documented upsert to restate an entry through. A session whose activity
        is cleared therefore keeps advertising the last tool it ran to any
        client rendering from the incremental cache, until that client
        re-fetches -- which the spec tells it to do on reconnect and never
        otherwise. `listSessions` and every fresh subscriber see the truth.

        Not worked around here. Encoding a retraction as `""`, or re-announcing
        the session with `root/sessionAdded`, would both be this host inventing
        wire semantics no other implementation agrees to. Recorded in
        `docs/research.md` §11 as a question for upstream.
        """
        # BEFORE the early return below. A chat's own title or activity can
        # change without moving anything the session summary projects, and
        # gating the chat catalogue on the session summary would drop exactly
        # those updates.
        await self._mirror_chats(session)
        current = self._project_summary(session)
        changes = {
            key: value
            for key, value in current.items()
            if key not in session.published_summary or session.published_summary[key] != value
        }
        if not changes:
            return
        session.published_summary = current
        session.title = current.get("title", session.title)
        await self._persist(session)
        await self.sequencer.notify(
            ROOT_URI,
            "root/sessionSummaryChanged",
            {"channel": ROOT_URI, "session": session.uri, "changes": changes},
        )

    async def _mirror_chats(self, session: _Session) -> None:
        """Bring `SessionState.chats[]` back in step with the chat channels.

        `ChatState` "inlines (denormalizes) every field" the catalogue entry
        carries, which means the two can disagree and only the host can stop
        them. Nothing did: the entry was written once at `session/chatAdded` and
        never touched again, so a client that renders its chat tabs from the
        catalogue -- which is what the catalogue is for -- showed every chat
        idle, unnamed, and stamped with the moment it was created.

        Partial, like the session summary it mirrors: "only fields present in
        `changes` are written; omitted fields are preserved", and `resource`
        "MUST NOT be carried in `changes`" because it is identity, not data.

        Which is why a RETRACTION cannot go through `changes` at all -- see
        `_republish_chat`.
        """
        for chat_uri in [session.chat_uri, *sorted(session.chat_uris - {session.chat_uri})]:
            state = self.sequencer.state_of(chat_uri)
            if not isinstance(state, Mapping):
                continue
            # `ChatState.movable` (1.0.0) is derived, never stored: the default
            # chat and a descendant are not movable, anything else is. Kept in
            # step here, so every change that could move it -- a chat added,
            # a move, a new default -- is caught by the same sweep.
            movable = self._movable(session, chat_uri)
            if (state.get("movable") is True) != movable:
                await self.sequencer.publish(
                    chat_uri, {"type": "chat/movableChanged", "movable": movable}
                )
                state = self.sequencer.state_of(chat_uri) or state
            # `is not None`, not `in`: `chat/activityChanged` reduces as a plain
            # JS spread, so clearing the activity leaves the key present holding
            # `undefined` -- `None` here. A wire frame carrying it would be a
            # schema violation, so it is filtered out and reported as gone.
            current = {
                key: state[key] for key in _CHAT_SUMMARY_FIELDS if state.get(key) is not None
            }
            # `ChatSummary.changes` (1.0.0) has no chat action to ride on, so it
            # is held on the session and enters the catalogue here.
            if chat_uri in session.chat_changes:
                current["changes"] = session.chat_changes[chat_uri]
            published = session.published_chats.get(chat_uri, {})
            changes = {k: v for k, v in current.items() if published.get(k) != v}
            retracted = [key for key in published if key not in current]
            if not changes and not retracted:
                continue
            session.published_chats[chat_uri] = current
            if retracted:
                await self._republish_chat(session, chat_uri, current)
                continue
            await self.sequencer.publish(
                session.uri,
                {"type": "session/chatUpdated", "chat": chat_uri, "changes": changes},
            )

    async def _republish_chat(
        self, session: _Session, chat_uri: str, current: Mapping[str, Any]
    ) -> None:
        """Restate one catalogue entry, because a field of it is GONE.

        `session/chatUpdated` merges -- the reference reducer is
        `{...chats[index], ...changes}` -- and every field `changes` declares is
        typed as its own non-null type (`"activity": {"type": "string"}`,
        `actions.schema.json`), so no value it can carry means "this field is
        gone". Omitting the key means "unchanged", which is the opposite. A chat
        that reported an activity and then stopped kept advertising it forever,
        in the host's OWN `SessionState`, against a chat channel that had
        already cleared it.

        The catalogue's one retraction is the upsert: "A chat was added to this
        session's catalog. Upsert semantics: if a chat with the same
        `summary.resource` already exists, the existing entry is replaced."
        Replaced *wholesale*, so the entry is rebuilt from the one already
        published rather than from the projection alone -- `origin` is on the
        catalogue entry and nowhere in `_CHAT_SUMMARY_FIELDS`, and losing it
        would make a side chat indistinguishable from an ordinary one.
        """
        catalogue = self.sequencer.state_of(session.uri)
        entries = catalogue.get("chats") if isinstance(catalogue, Mapping) else None
        entries = entries if isinstance(entries, list) else []
        entry = next(
            (
                e
                for e in entries
                if isinstance(e, Mapping) and js.strict_equal(e.get("resource"), chat_uri)
            ),
            None,
        )
        if entry is None:
            # No entry to replace. `session/chatAdded` would ADD one, which is
            # not what a retraction means, and `session/chatUpdated` no-ops on
            # an unknown chat -- so there is nothing to say.
            return
        summary = {
            **{k: v for k, v in entry.items() if k not in _CHAT_SUMMARY_FIELDS},
            "resource": chat_uri,
            **current,
        }
        await self.sequencer.publish(session.uri, {"type": "session/chatAdded", "summary": summary})

    def _session_for(self, channel: str) -> _Session | None:
        """The session owning a session, chat or annotations channel.

        A reverse lookup over the sessions the host minted, not a parse of the
        URI (invariant 15) -- `<session>/annotations` happens to be derivable,
        but session and chat URIs are client-chosen and opaque.
        """
        session = self._sessions.get(channel)
        if session is not None:
            return session
        return next(
            (
                s
                for s in self._sessions.values()
                if channel in s.chat_uris or channel == s.annotations_uri
            ),
            None,
        )

    async def _list_sessions(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        # "The server SHOULD return most-recently-modified entries first, so the
        # first page is the immediately useful one." The URI breaks ties into a
        # total order, without which a cursor could skip or repeat an entry.
        visible = sorted(
            (
                self._full_summary(session)
                for session in self._sessions.values()
                if self.policy.may_see_channel(connection.info, session.uri)
            ),
            key=lambda summary: (summary["modifiedAt"], summary["resource"]),
            reverse=True,
        )

        cursor = params.get("cursor")
        if cursor is not None:
            if not isinstance(cursor, str):
                raise errors.invalid_params("cursor must be a string")
            after = _decode_cursor(cursor)
            visible = [s for s in visible if (s["modifiedAt"], s["resource"]) < after]

        size = _page_size(params.get("limit"))
        page, rest = visible[:size], visible[size:]

        # A *successful* listSessions MUST carry `items`: the client's
        # `for...of summaries.items` sits outside its try/catch, so a malformed
        # success is fatal where an error response would have been tolerated.
        result: dict[str, Any] = {"items": page}
        if rest:
            # "A missing `nextCursor` signals the end of the collection" -- so it
            # is set only when there is genuinely another page, never eagerly.
            result["nextCursor"] = _encode_cursor(page[-1])
        return result

    async def _fetch_turns(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Load older turns into a chat. There are never any: state is in memory.

        This host keeps every turn of a chat in that chat's state and therefore
        never sets `ChatState.turnsNextCursor`, so there is no older page to
        page in. It is still implemented rather than refused, because the
        alternative reading -- `MethodNotFound` -- is wrong twice over: the
        command *is* supported, and a client cannot distinguish "this host does
        not page" from "this host is broken".

        Two MUSTs are honoured literally:

        * "the host MUST dispatch `chat/turnsLoaded` ... before responding" is
          unconditional, so an empty load still dispatches. With no turns and no
          cursor the reducer's result is the identity, which is the honest
          answer: nothing older exists.
        * "The host MUST reject unrecognised cursors with `InvalidParams`." We
          have never issued one, so every cursor is unrecognised.
        """
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        if not self.policy.may_see_channel(connection.info, channel):
            raise errors.AhpError(-32009, f"Not permitted to observe {channel}")
        if self.sequencer.reducer_of(channel) != "chat":
            raise errors.invalid_params(f"{channel} is not a chat channel")
        if params.get("cursor") is not None:
            raise errors.invalid_params("unrecognised turns cursor")

        await self.sequencer.publish(channel, {"type": "chat/turnsLoaded", "turns": []})
        return {}

    def _fetch_deferred_turns(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Materialize a range of deferred turns. This host never defers one.

        Deferring is a MAY, so every turn this host sends is already full, and
        "full turns in the range are left unchanged": there is nothing for
        `chat/turnsMaterialized` to replace and none is dispatched. The range
        is still checked, because the host "MUST reject" one it cannot find or
        that runs backwards, and a client must not read `{}` as success.
        """
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        if not self.policy.may_see_channel(connection.info, channel):
            raise errors.AhpError(-32009, f"Not permitted to observe {channel}")
        if self.sequencer.reducer_of(channel) != "chat":
            raise errors.invalid_params(f"{channel} is not a chat channel")
        first = params.get("turnId")
        # Absent means "only `turnId`"; an explicit null is not absent.
        last = params.get("endTurnId") if "endTurnId" in params else first
        if not isinstance(first, str) or not isinstance(last, str):
            raise errors.invalid_params("turnId and endTurnId must be strings")
        state = self.sequencer.state_of(channel)
        turns = state.get("turns") if isinstance(state, Mapping) else None
        start, end = js.index_of(turns, "id", first), js.index_of(turns, "id", last)
        if start < 0 or end < 0:
            raise errors.invalid_params("turnId or endTurnId is not a turn of this chat")
        if end < start:
            raise errors.invalid_params("endTurnId precedes turnId")
        return {}

    # ─── resources ───────────────────────────────────────────────────────

    async def _resource(
        self, connection: Connection, method: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The read half of the `resource*` family.

        Resolution happens **before** the policy is asked, so the policy sees the
        canonical URI rather than the name the peer used -- a peer that reaches a
        file through a symlink must not get a different answer from one that
        names it directly.
        """
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise errors.invalid_params("uri is required")
        # Validated before anything is looked up, so a bad range is
        # `InvalidParams` whether or not the resource exists.
        byte_range = _read_range(params) if method == "resourceRead" else None

        if method == "resourceRequest":
            return self._resource_request(connection, params, uri)

        if uri.startswith(COPY_SCHEME):
            return self._serve_plugin_copy(connection, method, uri, params, byte_range)

        # Host-owned content is answered BEFORE the provider is consulted, so a
        # changeset renders on a host that exposes no filesystem at all. VS
        # Code intercepts its own `git-blob:` scheme the same way.
        owner = self._content_owner(uri)
        if owner is not None:
            if not self.policy.may_see_channel(connection.info, owner.uri):
                raise errors.AhpError(-32009, f"Not permitted to read {uri}")
            if method == "resourceResolve":
                # A client STATS BEFORE IT READS. VS Code's filesystem provider
                # calls `stat()` first, and refusing that meant the diff editor
                # gave up before `resourceRead` was ever tried: "Unable to
                # resolve nonexistent file ...?_ah=..." about content this host
                # was holding and would happily have served.
                content = owner.content.get(uri)
                return ResourceInfo(
                    uri=uri,
                    type="file",
                    size=len(content.data),
                    content_type=content.content_type,
                ).to_wire()
            if method != "resourceRead":
                # `resourceList` on content, which is a file and not a
                # directory. Same answer the filesystem provider gives.
                raise errors.invalid_params(f"{uri} is not a directory")
            held = owner.content.get(uri)
            if byte_range is not None:
                return _ranged_from_whole(held, params.get("encoding"), byte_range)
            return _read_result(held, params.get("encoding"))

        if uri.startswith(CONTENT_SCHEME):
            # Host content no session holds (any more): not a path for the
            # filesystem provider to interpret.
            raise errors.AhpError(-32008, f"No such content: {uri}")

        operation = {"resourceResolve": "resolve", "resourceRead": "read"}.get(method, "list")
        # `followSymlinks` is declared on `ResourceResolveParams` and on nothing
        # else. Honouring it on read/list let a peer hand the policy the LINK's
        # URI -- `resolve(follow_symlinks=False)` answers with the name it was
        # given -- while `read` went on following the link to its target, so a
        # policy that refuses the target could be walked around by naming a link
        # to it.
        follow = params.get("followSymlinks") if method == "resourceResolve" else None
        info = await self.resources.resolve(uri, follow_symlinks=follow is not False)
        if not self.policy.may_access_resource(connection.info, operation, info.uri):
            raise errors.AhpError(-32009, f"Not permitted to {operation} {uri}")

        if method == "resourceResolve":
            wire = info.to_wire()
            if follow is False:
                # "Canonical URI after symlink resolution. Equal to the requested
                # URI when `followSymlinks` is `false`" (`ResourceResolveResult`
                # `.uri`). The walk canonicalises a symlinked PARENT even when
                # the final component is not a link, so the echo happens here --
                # AFTER the policy has seen the canonical path, never instead of
                # it.
                wire["uri"] = uri
            return wire
        if method == "resourceList":
            return {"entries": [e.to_wire() for e in await self.resources.list_dir(info.uri)]}

        if byte_range is not None and isinstance(self.resources, RangedResourceProvider):
            return await self._read_range(info, uri, byte_range, params.get("encoding"))
        self._within_read_budget(info.size, uri)
        content = await self.resources.read(info.uri)
        # Re-checked against what actually came back: `size` is advisory (a
        # provider may omit it, and a file can grow between the stat and the
        # read), and this is still ahead of the base64/JSON amplification that
        # turned a 64 MiB file into ~970 MB of resident host memory.
        self._within_read_budget(len(content.data), uri)
        if byte_range is not None:
            # A provider that cannot read part of a file: read it whole, within
            # the same budget as any read, and slice.
            return _ranged_from_whole(content, params.get("encoding"), byte_range)
        return _read_result(content, params.get("encoding"))

    async def _read_range(
        self,
        info: ResourceInfo,
        uri: str,
        byte_range: tuple[int, int | None],
        encoding: Any,
    ) -> dict[str, Any]:
        """A ranged read through a provider that reads ranges itself.

        The budget bounds the bytes returned, not the file, so a file above
        `max_read_bytes` is readable a slice at a time. It is checked before
        the read against what the range can return, and again on what came
        back, for the same reason as an unranged read.
        """
        position, length = byte_range
        provider = self.resources
        assert isinstance(provider, RangedResourceProvider)
        if length is not None:
            self._within_read_budget(length, uri)
        elif info.size is not None:
            self._within_read_budget(max(info.size - position, 0), uri)
        content, total = await provider.read_range(info.uri, position, length)
        self._within_read_budget(len(content.data), uri)
        return _ranged_read_result(content, encoding, position, total)

    def _within_read_budget(self, size: int | None, uri: str) -> None:
        """Refuse a read this host will not survive.

        Since upstream 1.2.0 a read may name a range, and through a provider
        that reads ranges (`RangedResourceProvider`) the bound applies to the
        slice, so a large file is served in pieces. A whole read, or any read
        through a provider without ranges, still holds the whole file, and
        above the bound cannot be served at all. One unprivileged read of a
        64 MiB file drove host RSS from 29 MB to 970 MB, which makes any
        served directory holding a video or a disk image an OOM lever for a
        peer that has only completed `initialize`.

        `PermissionDenied` because the spec has no size code (`AhpErrorCode` is
        -32001..-32011) and this is a refusal, not a malformed request or a
        missing file. The bound is `Host(max_read_bytes=...)`: an embedder
        serving large assets raises it, and `None` removes it.
        """
        if self.max_read_bytes is None or size is None or size <= self.max_read_bytes:
            return
        raise errors.AhpError(
            -32009,
            f"{uri} is {size} bytes, above this host's {self.max_read_bytes}-byte read limit",
        )

    def _resource_request(
        self, connection: Connection, params: Mapping[str, Any], uri: str
    ) -> dict[str, Any]:
        """Answer a request for access, honestly.

        This exists so a client stops retrying: without it a denied read becomes
        a deny/retry/deny loop, because the client has no way to ask whether
        asking again would help. The host cannot prompt anybody -- it has no UI --
        so the answer is whatever the standing policy already says, and a refusal
        is a refusal rather than "ask again later".
        """
        wanted = [
            operation
            for operation, requested in (
                ("read", params.get("read")),
                ("write", params.get("write")),
            )
            if requested
        ] or ["read"]
        for operation in wanted:
            if (
                operation == "write" and not is_writable(self.resources)
            ) or not self.policy.may_access_resource(connection.info, operation, uri):
                raise errors.AhpError(-32009, f"Not permitted to {operation} {uri}")
            # The JAIL, as well as the policy. This asked the policy alone, and
            # the default policy permits everything -- so the host granted
            # access to paths the resource provider then refused, one command
            # later. "After a successful `resourceRequest`, the caller MAY use
            # the corresponding `resource*` commands": a grant that does not
            # survive the next call is worse than a refusal, because the client
            # was told asking again would help.
            if not self._inside_the_jail(uri):
                raise errors.AhpError(-32009, f"Not permitted to {operation} {uri}")
        return {}

    async def _resource_write(
        self, connection: Connection, method: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The mutating half of the `resource*` family.

        Unlike the read half, the policy is asked **before** the provider is
        touched, using the requested URI: there is nothing to canonicalise
        against for a file that does not exist yet, and asking afterwards would
        mean creating it first.
        """
        provider = self.resources
        if not isinstance(provider, WritableResourceProvider) or not is_writable(provider):
            raise errors.AhpError(-32009, "This host does not permit writes")

        pair = method in ("resourceMove", "resourceCopy")
        uri = params.get("source") if pair else params.get("uri")
        destination = params.get("destination")
        if not isinstance(uri, str) or (pair and not isinstance(destination, str)):
            raise errors.invalid_params("uri is required")
        for target in (uri, destination) if pair else (uri,):
            if not self.policy.may_access_resource(connection.info, "write", str(target)):
                raise errors.AhpError(-32009, f"Not permitted to write {target}")

        if method == "resourceWrite":
            encoding = params.get("encoding")
            raw = params.get("data")
            if not isinstance(raw, str):
                raise errors.invalid_params("data is required")
            try:
                data = base64.b64decode(raw, validate=True) if encoding == _BASE64 else raw.encode()
            except (ValueError, binascii.Error) as exc:
                raise errors.invalid_params("data is not valid base64") from exc
            if_match = params.get("ifMatch")
            await provider.write(
                uri,
                data,
                mode=_write_mode(params),
                position=_write_position(params),
                create_only=bool(params.get("createOnly")),
                if_match=if_match if isinstance(if_match, str) else None,
            )
        elif method == "resourceMkdir":
            await provider.mkdir(uri)
        elif method == "resourceDelete":
            await provider.delete(uri, recursive=bool(params.get("recursive")))
        elif method == "resourceMove":
            await provider.move(
                uri, str(destination), fail_if_exists=bool(params.get("failIfExists"))
            )
        else:
            await provider.copy(
                uri, str(destination), fail_if_exists=bool(params.get("failIfExists"))
            )
        return {}

    # ─── the reverse direction ───────────────────────────────────────────

    async def read_client_resource(self, connection: Connection, uri: str) -> bytes:
        """Read a URI only the CLIENT can resolve.

        `resource*` is symmetrical -- "MAY be sent in either direction" -- and
        this is the direction that exists so a host can fetch client-published
        content: a `virtual://my-client/...` plugin lives in the client's
        memory and no filesystem here will ever find it.
        """
        result = await self.outbound.call(
            connection,
            "resourceRead",
            {"channel": ROOT_URI, "uri": uri},
            send=connection.enqueue,
        )
        data = result.get("data") if isinstance(result, Mapping) else None
        if not isinstance(data, str):
            raise errors.internal_error(f"client returned no content for {uri}")
        if (result or {}).get("encoding") == _BASE64:
            try:
                return base64.b64decode(data, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise errors.internal_error(f"client returned invalid base64 for {uri}") from exc
        return data.encode()

    async def list_client_resource(self, connection: Connection, uri: str) -> list[Any]:
        result = await self.outbound.call(
            connection,
            "resourceList",
            {"channel": ROOT_URI, "uri": uri},
            send=connection.enqueue,
        )
        entries = result.get("entries") if isinstance(result, Mapping) else None
        return entries if isinstance(entries, list) else []

    async def relay_to_client(
        self, session_uri: str, method: str, params: Mapping[str, Any]
    ) -> Any:
        """Ask one client of *session_uri* to answer an agent's request (`RelaysToClients`).

        See `ahp_host.core.client_ext` for who is asked. Raises `NoRelayClientError` when no
        client qualifies, and `ClientRelayError` for the client's own error, a timeout or a
        dropped connection.
        """
        state = self.sequencer.state_of(session_uri)
        listed = state.get("activeClients") if isinstance(state, Mapping) else None
        active = [c["clientId"] for c in listed or () if isinstance(c, Mapping)]
        watching = self.sequencer.subscribers_of(session_uri)
        # A drive-level action as the probe: a connection the policy would not let prompt or
        # cancel on this session must not be able to answer for its agent.
        probe = {"type": "chat/turnCancelled"}
        session = self._sessions.get(session_uri)
        owner = session.principal if session is not None else None
        publishers = session.active_publishers if session is not None else {}
        candidates = [
            connection
            for connection in list(self._connections)
            if connection in watching
            and self.policy.may_dispatch(connection.info, session_uri, probe)
            # The session's active client, or a client of its owner: a drive grantee that is
            # not the active client is never asked, so it cannot answer for the owner's agent.
            # `clientId` is asserted and not unique (it is readable in `activeClients`), so a
            # connection is the active client only when its principal published that entry.
            and (
                (
                    connection.client_id in active
                    and publishers.get(connection.client_id) == self._principal_of(connection)
                )
                or self._principal_of(connection) == owner
            )
        ]
        chosen = choose_client(candidates, method, active)
        if chosen is None:
            raise NoRelayClientError(method)
        try:
            return await self.outbound.call(
                chosen,
                CLIENT_EXTENSION_METHOD,
                request_params(session_uri, method, params),
                send=chosen.enqueue,
                timeout=self.client_relay_timeout,
            )
        except errors.AhpError as error:
            raise ClientRelayError(error.code, error.message, error.data) from error

    async def expand_client_plugin(
        self, connection: Connection, session_uri: str, plugin: Mapping[str, Any]
    ) -> None:
        """Parse a client-published plugin and surface it with its children.

        This is why the reverse direction exists. A client "MAY synthesize a
        virtual plugin in memory and rely on the host to expand it into concrete
        children" -- and until the host does, the plugin renders as a container
        with nothing in it, which is exactly what a client sees today from a
        host that ignores `activeClient.customizations`.

        Everything the client sent survives verbatim. ADR 0001's decisive
        requirement is that the host is authoritative for state it replays to
        clients NEWER than itself, so a parser that rebuilt the entry through
        closed models would silently drop fields it does not know about -- and
        the client that published them would get them back missing.
        """
        session = self._sessions.get(session_uri)
        if session is None:
            return
        expanded = dict(plugin)
        expanded["children"] = await self._plugin_children(connection, plugin)
        if isinstance(expanded.get("id"), str):
            # The CLIENT's entry, kept through any later provider replacement.
            session.contributed_customizations.add(expanded["id"])
        # `customizationUpdated` upserts one container by id and replaces it
        # entirely, children included -- there is no field-level merge and no
        # per-child action, so the whole container goes every time.
        await self.sequencer.publish(
            session_uri,
            {"type": "session/customizationUpdated", "customization": expanded},
        )
        await self._mirror_summary(session)

    async def _plugin_children(
        self, connection: Connection, plugin: Mapping[str, Any]
    ) -> list[Any]:
        """The children of a client-published plugin, read from the client.

        A failure to read one child drops that child, not the plugin: a
        half-expanded plugin is more use than none, and the alternative is that
        one unreadable file hides every skill beside it.
        """
        uri = plugin.get("uri")
        if not isinstance(uri, str):
            return list(plugin.get("children") or [])

        try:
            entries = await self.list_client_resource(connection, uri)
        except errors.AhpError:
            # A plugin whose `uri` is a FILE, not a container. The spec says
            # clients publish "always container-shaped plugins", but the only
            # third-party client in the wild publishes one plugin per agent
            # file and answers ENOTDIR to the list -- so a host that only
            # handles containers renders every one of them empty.
            #
            # Read as a single child instead. That is what the publication
            # plainly means, and being strict here would only make the feature
            # not work.
            return self._single_file_children(plugin, uri)

        children: list[Any] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            name = entry.get("name")
            if not isinstance(name, str):
                continue
            if entry.get("type") == "directory":
                # A skill is a directory holding `SKILL.md`, not a file. Only
                # that one shape recurses; a general walk would follow a plugin
                # into whatever it happened to contain.
                nested = await self._skill_in_directory(connection, plugin, uri, name)
                if nested is not None:
                    children.append(nested)
                continue
            child_uri = f"{uri.rstrip('/')}/{name}"
            try:
                content = await self.read_client_resource(connection, child_uri)
            except Exception:
                _log.debug("could not read client plugin child %s", child_uri)
                continue
            child = _child_customization(plugin, child_uri, name, content)
            if child is not None:
                children.append(child)
        return children

    async def _skill_in_directory(
        self, connection: Connection, plugin: Mapping[str, Any], uri: str, name: str
    ) -> dict[str, Any] | None:
        """`skills/<name>/SKILL.md` -- the one child shape that is a directory."""
        skill_uri = f"{uri.rstrip('/')}/{name}/SKILL.md"
        try:
            content = await self.read_client_resource(connection, skill_uri)
        except Exception:
            return None
        child = _child_customization(plugin, skill_uri, "SKILL.md", content)
        if child is not None and not _title_of(content.decode(errors="replace")):
            # No front-matter name: the directory names the skill.
            child["name"] = name
        return child

    def _single_file_children(self, plugin: Mapping[str, Any], uri: str) -> list[Any]:
        """A file-shaped plugin's one child: the file, named for the plugin.

        The name comes from the plugin rather than the filename, because a
        client that published a file as a plugin already told us what to call
        it -- and it is the string a user will recognise.
        """
        name = uri.rsplit("/", 1)[-1]
        child = _child_customization(plugin, uri, name, b"")
        if child is None:
            return []
        published = plugin.get("name")
        if isinstance(published, str) and published:
            child["name"] = published
        return [child]

    # ─── terminals ───────────────────────────────────────────────────────

    async def _create_terminal(self, connection: Connection, params: Mapping[str, Any]) -> None:
        """Open a terminal, if a backend was installed and the policy allows it.

        The default backend declines with `PermissionDenied`, not
        `MethodNotFound` -- once the method is registered it exists, and -32601
        for a request the host parsed and rejected would tell a client to stop
        asking for terminals entirely rather than that this one was refused.

        Returns ``None``: `CommandMap` declares `result: null` for every
        create/dispose lifecycle command, and the reference host serializes
        `result ?? null` -- `{}` failed a strictly-validating peer on every
        terminal it opened, while `createSession` on the same host correctly
        answered `null`.
        """
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        if self.sequencer.has_channel(channel):
            # `AlreadyExists` (-32010), not `SessionAlreadyExists` (-32003).
            # -32003 is defined as "a session with the given URI already
            # exists", and the shared helper's message says "Session" -- so a
            # client re-creating a terminal it forgot about was told a session
            # collided, on a URI that names no session. -32010 is the general
            # "the target resource already exists and the operation does not
            # allow overwriting", which is exactly this.
            raise errors.AhpError(
                AHP_ERROR_CODES["AlreadyExists"], f"Channel already exists: {channel}"
            )
        claim = claim_from_wire(params.get("claim"))
        if claim is None:
            raise errors.invalid_params("a valid claim is required")
        verdict = self.policy.may_create_terminal(connection.info, params)
        if not verdict:
            self._audit("terminal.refused", connection, channel=channel, allowed=False)
            # A `Denied("...")` from the policy replaces this message. Worth doing
            # here above anywhere else: a client renders a refused terminal as
            # "the terminal process failed to launch", so the default reads as a
            # crash rather than as a host that does not offer terminals.
            raise errors.AhpError(
                -32009, policy_mod.reason_or(verdict, "Not permitted to create a terminal")
            )

        cols, rows = params.get("cols"), params.get("rows")
        # `cwd` is passed through as the CLIENT asked for it, and it is the
        # backend's job to refuse one it should not honour -- the host has no
        # filesystem opinion here, and inventing one would be a second, weaker
        # jail beside the resource provider's.
        request = TerminalRequest(
            channel=channel,
            claim=claim,
            name=params.get("name") if isinstance(params.get("name"), str) else None,
            cwd=params.get("cwd") if isinstance(params.get("cwd"), str) else None,
            cols=cols if isinstance(cols, int) else None,
            rows=rows if isinstance(rows, int) else None,
        )

        terminal = _Terminal(channel=channel, parser=ShellIntegrationParser())
        # In the live map BEFORE the process exists. A pty backend arms its
        # reader inside `create`, so the child's first bytes -- a fast prompt,
        # an immediate error -- can reach `_on_terminal_output` while this
        # method is still awaiting registration below. With no entry they were
        # returned to nobody; with an un-`ready` entry they are buffered and
        # flushed once the channel can carry them.
        self._live_terminals[channel] = terminal
        try:
            process = await self.terminals.create(
                request, lambda chunk: self._on_terminal_output(channel, chunk)
            )
        except BaseException:
            # The refusing default backend raises here; a half-created entry
            # must not make the URI look occupied to the retry.
            self._live_terminals.pop(channel, None)
            raise
        terminal.process = process

        state: dict[str, Any] = {
            "content": [],
            "claim": claim.to_wire(),
            # Required since 0.9.0; `terminal/exited` moves it to `exited`.
            "lifecycle": dict(_TERMINAL_RUNNING),
            "isPty": process.is_pty,
            # `title` is REQUIRED by `TerminalState`, and `name` is OPTIONAL on
            # `CreateTerminalParams`, so the fallback is not a nicety: an
            # unnamed terminal published a state that failed the whole
            # `Snapshot.state` union while the root catalogue substituted
            # "Terminal" -- one terminal with two titles, one of them invalid.
            # `or`, not `is None`: `name: ""` is schema-valid and renders as a
            # blank tab, which is the same unusable row by another route.
            "title": request.name or _DEFAULT_TERMINAL_TITLE,
        }
        for key, value in (
            ("cwd", request.cwd),
            ("cols", request.cols),
            ("rows", request.rows),
        ):
            if value is not None:
                state[key] = value
        # Bound at registration, never routed from the scheme: VS Code uses
        # three `agenthost-terminal:` forms and the spec's examples use a
        # fourth (invariant 15).
        try:
            await self.sequencer.register_channel(channel, state, "terminal")
        except BaseException:
            self._live_terminals.pop(channel, None)
            await terminal.close()
            raise
        self._channel_created(connection, channel)
        # Everything the child wrote during the spawn window, in order, BEFORE
        # `ready` flips: a chunk arriving mid-flush is appended behind the ones
        # being flushed, and nothing runs between the loop's final empty check
        # and the flip, so order is preserved and nothing is dropped.
        while terminal.early_output:
            await self._publish_terminal_output(terminal, terminal.early_output.pop(0))
        terminal.ready = True
        # Nothing published `terminal/exited`, so a shell that ended left the
        # channel looking live forever and the client's tab never closed: the
        # last frame after `exit 7` was the input echo, and then silence.
        terminal.reaper = asyncio.create_task(self._reap_terminal(terminal))
        self._background.add(terminal.reaper)
        terminal.reaper.add_done_callback(self._background.discard)
        await self._publish_terminal_catalogue()
        self._audit("terminal.created", connection, channel=channel)
        return

    async def _reap_terminal(self, terminal: _Terminal) -> None:
        """Wait for the child and announce its exit.

        Ordering matters and is not a nicety: the parser is flushed FIRST, so
        the tail of a burst -- everything the shell wrote between the last read
        and its exit -- reaches the client before `terminal/exited`, rather
        than after a frame that says there is nothing more coming.
        """
        process = terminal.process
        if process is None:
            return
        try:
            exit_code = await process.wait()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("terminal %s: waiting on the child failed", terminal.channel)
            exit_code = None

        if terminal.channel not in self._live_terminals:
            # Disposed while we were waiting. `disposeTerminal` already dropped
            # the channel, and publishing onto a dropped channel is a no-op --
            # but announcing an exit for a terminal the client has forgotten is
            # noise even when it is harmless.
            return

        # Feeding `b""` would NOT do this: `flush()` returns the held bytes,
        # and re-parsing nothing discards them. Without it the tail of a burst
        # -- everything written between the last read and the exit -- is lost.
        await self._publish_terminal_items(terminal, terminal.parser.flush().items)
        action: dict[str, Any] = {"type": "terminal/exited"}
        if exit_code is not None:
            action["exitCode"] = exit_code
        await self.sequencer.publish(terminal.channel, action)
        await self._publish_terminal_catalogue()
        _log.info("terminal %s exited with %s", terminal.channel, exit_code)

    async def _dispose_terminal(self, connection: Connection, params: Mapping[str, Any]) -> None:
        # `result: null` per the CommandMap, on BOTH paths -- see
        # `_create_terminal`.
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        # Authorized BEFORE anything is removed. Popping first meant an
        # unauthorized caller still evicted the terminal from the live map on
        # its way to being refused -- the refusal was returned and the damage
        # was already done.
        if not self.policy.may_see_channel(connection.info, channel):
            raise errors.AhpError(-32009, f"Not permitted to dispose {channel}")
        terminal = self._live_terminals.pop(channel, None)
        if terminal is None:
            # Disposal is idempotent. Erroring here made a client that failed
            # to CREATE a terminal fail again trying to clean it up, which is
            # how this host answered every one of VS Code's three disposals
            # with an error after refusing all three creations.
            return
        await terminal.close()
        await self.sequencer.drop_channel(channel)
        self._channel_dropped(channel)
        await self._publish_terminal_catalogue()
        self._audit("terminal.disposed", connection, channel=channel)
        return

    async def _publish_terminal_catalogue(self) -> None:
        """`RootState.terminals`. Full replacement, as the reducer expects."""
        await self.sequencer.publish(
            ROOT_URI,
            {
                "type": "root/terminalsChanged",
                "terminals": [
                    {"resource": uri, **_terminal_info(self.sequencer.state_of(uri))}
                    for uri in self._live_terminals
                ],
            },
        )

    def _on_terminal_output(self, channel: str, chunk: bytes) -> Any:
        terminal = self._live_terminals.get(channel)
        if terminal is None:
            return None
        if not terminal.ready:
            # Output that raced ahead of channel registration. Buffered here,
            # synchronously, so it keeps stream order with everything that
            # follows; `_create_terminal` flushes it once publishing can reach
            # a subscriber.
            terminal.early_output.append(chunk)
            return None
        return self._spawn_result(self._publish_terminal_output(terminal, chunk))

    def _spawn_result(self, coroutine: Coroutine[Any, Any, None]) -> None:
        self._spawn(coroutine)

    async def _publish_terminal_output(self, terminal: _Terminal, chunk: bytes) -> None:
        """Map one read into actions, **in stream order**.

        The order matters: a single read can carry
        `output ESC]633;D ESC]633;C output`, and treating the chunk as
        (all text, then all events) would append the second half of the output
        to the wrong content part.
        """
        await self._publish_terminal_items(terminal, terminal.parser.feed(chunk).items)

    async def _publish_terminal_items(self, terminal: _Terminal, items: Sequence[Any]) -> None:
        """Publish already-parsed output. Shared with the exit path, which has
        a `flush()` result rather than a chunk to feed."""
        channel = terminal.channel
        for item in items:
            if isinstance(item, str):
                if item:
                    await self.sequencer.publish(channel, {"type": "terminal/data", "data": item})
                continue
            if not terminal.announced:
                terminal.announced = True
                await self.sequencer.publish(
                    channel, {"type": "terminal/commandDetectionAvailable"}
                )
            if isinstance(item, CommandLine):
                terminal.pending_command = item.command_line
            elif isinstance(item, CommandStart):
                terminal.command_id = f"cmd-{uuid.uuid4()}"
                await self.sequencer.publish(
                    channel,
                    {
                        "type": "terminal/commandExecuted",
                        "commandId": terminal.command_id,
                        "commandLine": terminal.pending_command,
                        # "Unix timestamp (ms)", declared `number`. We sent an
                        # ISO string, which the client stores and then does
                        # arithmetic on.
                        "timestamp": _unix_ms(),
                    },
                )
                terminal.started_ms = _unix_ms()
                terminal.pending_command = ""
            elif isinstance(item, CommandFinished) and terminal.command_id is not None:
                await self.sequencer.publish(
                    channel,
                    {
                        "type": "terminal/commandFinished",
                        "commandId": terminal.command_id,
                        # OMITTED when the shell reported none, never an
                        # explicit null: the schema declares `exitCode` an
                        # optional number ("`undefined` if the shell did not
                        # report one"), and the reducer writes the value
                        # through into `TerminalCommandPart` -- so a published
                        # null failed the action schema AND every later
                        # snapshot of the channel. Same handling as
                        # `terminal/exited` above.
                        **({"exitCode": item.exit_code} if item.exit_code is not None else {}),
                        # The client renders `finish(exitCode, durationMs)` and
                        # falls back to `??0`, so omitting it made every
                        # command read as instantaneous.
                        **(
                            {"durationMs": max(0, _unix_ms() - terminal.started_ms)}
                            if terminal.started_ms
                            else {}
                        ),
                    },
                )
                terminal.started_ms = 0
                terminal.command_id = None
            elif isinstance(item, CwdReported):
                # OSC 633 reports a PATH; `terminal/cwdChanged.cwd` is a URI,
                # as is `TerminalState.cwd`. Publishing the path raw was the
                # mirror image of the bug that made a client's `file:` URI
                # unusable as a directory -- the same confusion, the other way.
                await self.sequencer.publish(
                    channel, {"type": "terminal/cwdChanged", "cwd": _cwd_uri(item.cwd)}
                )
        self._trim_terminal(channel)

    async def _open_provider_terminal(
        self,
        session: _Session,
        claim: TerminalSessionClaim,
        *,
        title: str,
        cwd: str | None,
    ) -> _ProviderTerminal:
        channel = f"ahp-terminal:/{uuid.uuid4()}"
        state: dict[str, Any] = {
            "content": [],
            "claim": claim.to_wire(),
            "lifecycle": dict(_TERMINAL_RUNNING),
            # Plain text: the agent's output, not a pty's.
            "isPty": False,
            "title": title or _DEFAULT_TERMINAL_TITLE,
        }
        if cwd is not None:
            state["cwd"] = cwd
        await self.sequencer.register_channel(channel, state, "terminal")
        self._channel_created(None, channel, session=session.uri)
        session.terminals[channel] = claim.chat
        return _ProviderTerminal(self, session, channel)

    async def _set_canvas(self, session: _Session, chat: str, canvas: Canvas) -> str:
        """Register a canvas channel, or replace its state (`canvas/stateChanged`)."""
        state = canvas.to_wire()
        key = (chat, canvas.instance_id)
        channel = session.canvases.get(key)
        if channel is not None:
            if self.sequencer.state_of(channel) != state:
                await self.sequencer.publish(
                    channel, {"type": "canvas/stateChanged", "canvas": state}
                )
            return channel
        channel = f"ahp-canvas:/{uuid.uuid4()}"
        await self.sequencer.register_channel(channel, state, "canvas")
        self._channel_created(None, channel, session=session.uri)
        session.canvases[key] = channel
        await self._publish_canvas_references(session, chat)
        return channel

    async def _remove_canvases(
        self, session: _Session, chat: str, instance_ids: Sequence[str] | None = None
    ) -> None:
        """Withdraw some of *chat*'s canvases, or all of them for ``None``."""
        removed = False
        for key, channel in list(session.canvases.items()):
            if key[0] != chat or (instance_ids is not None and key[1] not in instance_ids):
                continue
            del session.canvases[key]
            await self.sequencer.drop_channel(channel)
            self._channel_dropped(channel)
            removed = True
        if removed and chat in session.chat_uris:
            await self._publish_canvas_references(session, chat)

    async def _publish_canvas_references(self, session: _Session, chat: str) -> None:
        """`chat/canvasesChanged`: the chat's whole list, or absent when empty.

        Absent rather than `[]`: the reducer re-adds the key only for a truthy
        value, and "no canvases" is what an absent list already says.
        """
        references = [
            {"resource": channel}
            for (owner, _), channel in session.canvases.items()
            if owner == chat
        ]
        action: dict[str, Any] = {"type": "chat/canvasesChanged"}
        if references:
            action["canvases"] = references
        await self.sequencer.publish(chat, action)

    async def _run_external_turn(
        self,
        session: _Session,
        channel: str,
        text: str,
        run: Callable[[TurnSink], Awaitable[None]],
        kind: str,
        *,
        on_end: Callable[[], object] | None = None,
    ) -> bool:
        """Start a turn no client asked for, on *channel*, run by *run*.

        `kind` is the turn message's `MessageOrigin.kind`: ``user`` for a
        message typed elsewhere, ``agent`` for the prompt a parent agent gave
        a worker chat. *on_end* runs when the turn's task finishes, however it
        finishes (see `ProviderChat.run_turn`).
        """
        state = self.sequencer.state_of(channel)
        if not isinstance(state, Mapping) or state.get("activeTurn") is not None:
            return False
        started = {
            "type": "chat/turnStarted",
            "turnId": f"external-{uuid.uuid4()}",
            "startedAt": now_iso(),
            # `Message.origin` is required (`state.schema.json` Message). Left
            # out, the turn broke every client that decodes chat state strictly:
            # the iOS client could not open the chat at all.
            "message": {"text": text, "origin": {"kind": kind}},
        }
        # Published, then run -- the same order as a queued message, for the
        # same reason: there is no client dispatch to have published it.
        await self.sequencer.publish(channel, started)
        await self._start_turn(session, channel, started, _ExternalTurn(run))
        task = session.turns.get(channel)
        if on_end is not None:
            if task is None:
                _call_on_end(on_end)
            else:
                task.add_done_callback(lambda _task: _call_on_end(on_end))
        return True

    async def _open_tool_chat(
        self,
        session: _Session,
        parent: str,
        title: str,
        tool_call_id: str,
        interactivity: str,
    ) -> _ProviderChat:
        """A worker chat spawned by a tool call -- a subagent's own conversation.

        Its `ChatOrigin` is `{kind: "tool", chat, toolCallId}`, the reverse of
        the `ToolResultSubagentContent` the spawning call can carry, and it
        sits under its parent in the host's hierarchy: not movable on its own,
        moved with the parent. Read-only by default ("agent team workers").
        """
        chat = f"ahp-chat:/{uuid.uuid4()}"
        # Resolved before the chat exists, and failing closed (nothing recorded):
        # - a worker's worker inherits its parent's origin; a worker parent with
        #   none must not fall back to its own `external-` turn;
        # - otherwise the turn is the parent's active turn, but only while that
        #   turn still holds the spawning tool call. A client that cancelled the
        #   run's turn and started another meanwhile leaves a late worker unbound
        #   rather than bound to a turn that did not ask for it. (Tool call ids
        #   are the provider's, so a provider reusing one across turns can still
        #   match; the host has no better owner to name.)
        origin_turn: OriginTurn | None = None
        if parent in session.provider_chats:
            origin_turn = session.origin_turns.get(parent)
        else:
            parent_state = self.sequencer.state_of(parent)
            active = parent_state.get("activeTurn") if isinstance(parent_state, Mapping) else None
            turn_id = active.get("id") if isinstance(active, Mapping) else None
            if (
                isinstance(turn_id, str)
                and turn_id
                and _pending_tool_call(parent_state, turn_id, tool_call_id) is not None
            ):
                origin_turn = OriginTurn(parent, turn_id)
        if origin_turn is not None:
            session.origin_turns[chat] = origin_turn
        tool_state: dict[str, Any] = {
            "resource": chat,
            "title": title or _DEFAULT_CHAT_TITLE,
            "status": _STATUS_IDLE,
            "modifiedAt": now_iso(),
            "turns": [],
            "origin": {"kind": "tool", "chat": parent, "toolCallId": tool_call_id},
            "interactivity": interactivity,
        }
        # From the chat that spawned it, not the session: a worker used to run
        # on whatever its parent chat ran on, and the parent may be stricter.
        parent_provider = session.chat_providers.get(parent)
        if parent_provider is not None:
            # A worker of a foreign chat is that agent's: it runs, is told its config
            # and is closed with the guest, and says so (`provider`). Its config is the
            # parent's, never the session's, which does not describe that agent.
            tool_state["provider"] = parent_provider
            parent_state = self.sequencer.state_of(parent)
            parent_config = (
                parent_state.get("config") if isinstance(parent_state, Mapping) else None
            )
            if isinstance(parent_config, Mapping):
                tool_state["config"] = copy.deepcopy(dict(parent_config))
            session.chat_providers[chat] = parent_provider
        else:
            self._seed_chat(tool_state, self.sequencer.state_of(session.uri), parent)
        await self.sequencer.register_channel(chat, tool_state, "chat")
        self._channel_created(None, chat, session=session.uri)
        session.chat_uris.add(chat)
        session.provider_chats.add(chat)
        # Not announced -- the provider asked for it and holds the handle --
        # but known to the agent, so a client disposing it is `chat_closed`.
        session.opened_chats.add(chat)
        # The worker's values, which the agent has never heard (it holds the
        # handle, not the config). Failing closed like `createChat`.
        if not await self._tell_chat_config(session, chat):
            await self._rollback_chat(session, chat)
            raise errors.internal_error(
                "the agent could not be given the worker chat's config, so it was not opened"
            )
        entry, projected = self._chat_entry(session, chat)
        session.published_chats[chat] = projected
        await self.sequencer.publish(session.uri, {"type": "session/chatAdded", "summary": entry})
        await self._mirror_summary(session)
        return _ProviderChat(self, session, chat)

    async def _drop_provider_terminals(self, session: _Session, chat: str | None = None) -> None:
        """Drop the provider terminals of *chat*, or of the whole session.

        "The retained terminal resource follows the lifecycle of its owning
        chat or session" -- after this a subscribe finds nothing, which is the
        `NotFound` the spec allows once the owner is gone.
        """
        for channel, owner in list(session.terminals.items()):
            if chat is not None and owner != chat:
                continue
            del session.terminals[channel]
            await self.sequencer.drop_channel(channel)
            self._channel_dropped(channel)

    def _trim_terminal(self, channel: str) -> None:
        """Drop the oldest scrollback, silently.

        The guide licenses either side trimming independently. Publishing a
        server-side `terminal/cleared` -- what the reference host does -- is
        rejected here because the protocol has no partial-trim action: `cleared`
        wipes the whole buffer, so trimming the oldest 10% would blank the
        screen of every subscriber, including ones with memory to spare.
        """
        state = self.sequencer.state_of(channel)
        if not isinstance(state, Mapping):
            return
        content = state.get("content")
        if not isinstance(content, list):
            return
        trimmed = trim_scrollback(content)
        if trimmed is not content and trimmed != content:
            self.sequencer._states[channel] = {**state, "content": trimmed}

    # ─── authentication ──────────────────────────────────────────────────

    def _protected_resources(self) -> list[ProtectedResource]:
        """Every resource any agent here advertises, each once."""
        seen: dict[str, ProtectedResource] = {}
        for each in self.providers.values():
            for wire in each.agent.protected_resources:
                resource = ProtectedResource.from_wire(wire)
                seen.setdefault(resource.resource, resource)
        return list(seen.values())

    async def _authenticate(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Accept a token for an upstream service the AGENT talks to.

        **This is not a login.** It never gates the AHP connection -- admission
        happened at `initialize`, and `Policy` decided it. What arrives here is a
        credential for something else entirely, and the host is a courier for it.

        The resource must be one the host advertised. Accepting an unadvertised
        one would let a peer fill the store with credentials for services this
        agent never mentioned, and give it no way to learn that they are useless.

        "Advertised" is three mechanisms, not one: "whether declared statically
        in `AgentInfo.protectedResources`, or discovered dynamically from a live
        `McpServerAuthRequiredState.resource` or
        `ToolCallAuthRequiredState.auth.resource` ... Servers MUST accept any
        `resource` value they have themselves advertised through one of these
        three mechanisms." Checking only the static list deadlocked the step-up
        flow for any provider that challenges for a resource it never declared
        up front: the client's token was refused -32602 and the parked call
        could never clear.
        """
        resource = params.get("resource")
        token = params.get("token")
        if not isinstance(resource, str) or not isinstance(token, str):
            raise errors.invalid_params("resource and token are required")

        # `target` (c5628cd4): the one MCP server this token is for. PRESENT is
        # what matters -- an explicit `null` is not an absent key (invariant 18),
        # and a target we cannot read must never degrade into an untargeted
        # push, which is the very leak the field exists to prevent.
        target: tuple[str, str] | None = None
        target_detail: dict[str, Any] = {}
        if "target" in params:
            target_detail = _target_detail(params["target"])
            try:
                target = _authenticate_target(params["target"])
            except errors.AhpError as refusal:
                self._audit(
                    "auth.refused",
                    connection,
                    allowed=False,
                    reason=refusal.message,
                    detail={"resource": resource, **target_detail},
                )
                raise

        known = {r.resource for r in self._protected_resources()}
        if resource not in known and resource not in self._dynamic_resources:
            raise errors.invalid_params(f"{resource!r} is not a protected resource of this agent")
        if not self.policy.may_push_token(connection.info, resource):
            self._audit("auth.refused", connection, allowed=False, detail={"resource": resource})
            raise errors.AhpError(-32009, f"Not permitted to authenticate {resource}")

        if target is not None:
            try:
                self._check_authenticate_target(connection, target, resource, revoking=token == "")
            except errors.AhpError as refusal:
                self._audit(
                    "auth.refused",
                    connection,
                    allowed=False,
                    reason=refusal.message,
                    detail={"resource": resource, **target_detail},
                )
                raise
        session_uri, customization_id = target if target is not None else (None, None)
        grant_key = (resource, session_uri, customization_id)

        expires_in = params.get("expiresIn")
        if expires_in is not None and (
            isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in < 1
        ):
            # "When supplied, the value MUST be a positive integer." A zero or
            # negative lifetime is a token the client already knows is dead.
            raise errors.invalid_params("expiresIn must be a positive integer")

        self._cancel_token_expiry(grant_key)
        if token == "":
            # "An empty `token` revokes authentication for the resource." Not a
            # credential, so nothing it could resolve: parked calls stay parked.
            # With a target, only that server's grant: the agent-level one (and
            # every other server's) is not what this client was talking about.
            self.tokens.revoke(resource, session=session_uri, customization_id=customization_id)
            self._audit("auth.revoked", connection, detail={"resource": resource, **target_detail})
            return {}

        raw_scopes = params.get("scopes")
        scopes = (
            [s for s in raw_scopes if isinstance(s, str)] if isinstance(raw_scopes, list) else None
        )
        grant = self.tokens.push(
            resource,
            token,
            scopes=scopes,
            client_id=connection.client_id,
            expires_in=expires_in,
            session=session_uri,
            customization_id=customization_id,
        )
        if expires_in is not None:
            self._token_expiry[grant_key] = asyncio.get_running_loop().call_later(
                expires_in, lambda: self._spawn(self._expire_token(grant_key, grant))
            )
        await self._resolve_auth_challenges(resource, scopes, target=target)
        # The resource -- and for a targeted push the session and server it was
        # for -- never the token. `AuditEvent` carries identifiers only, and a
        # credential in an audit record is a credential on disk.
        self._audit("auth.accepted", connection, detail={"resource": resource, **target_detail})
        # `AuthenticateResult` is `{}` on the wire. The reference's internal type
        # says `{authenticated: boolean}`; the wire handler returns `{}`, and the
        # spec agrees with the wire.
        return {}

    def _cancel_token_expiry(self, key: tuple[str, str | None, str | None]) -> None:
        timer = self._token_expiry.pop(key, None)
        if timer is not None:
            timer.cancel()

    async def _expire_token(
        self, key: tuple[str, str | None, str | None], grant: TokenGrant
    ) -> None:
        """A pushed token reached its `expiresIn`: drop it and say so.

        Only if the grant is still the one this timer was armed for -- a
        refresh pushed in the meantime replaced it and cancelled the timer, but
        a timer that already fired must not revoke the new token. *key* is the
        grant's own, so a targeted grant's timer drops that grant and nothing
        else.
        """
        self._token_expiry.pop(key, None)
        if not self.tokens.revoke_grant(grant):
            return
        resource, session, _customization_id = key
        # "When `reason` is `expired`, the client MUST acquire a new credential
        # or renew the existing credential" -- the reason is what stops a
        # client blindly replaying the token it just pushed. A targeted grant
        # concerns one session, so it is said there rather than to every client
        # of the host (`AuthRequiredParams.channel` may name any channel).
        with contextlib.suppress(Exception):
            await self.notify_auth_required(
                resource, reason="expired", channel=ROOT_URI if session is None else session
            )

    def _advertise_resource(self, resource: str) -> None:
        """Record a protected resource advertised through a live challenge.

        Called from the turn sink (`ToolCallAuthRequiredState.auth.resource`)
        and the publisher (`McpServerAuthRequiredState.resource`), the two
        dynamic mechanisms `authenticate` MUST honour alongside the static
        `AgentInfo` list.
        """
        self._dynamic_resources.add(resource)

    def _check_authenticate_target(
        self,
        connection: Connection,
        target: tuple[str, str],
        resource: str,
        *,
        revoking: bool,
    ) -> None:
        """Refuse a `target` that does not name an MCP server this peer may feed.

        Every refusal is `InvalidParams`: "The host MUST reject an unknown
        session or customization, or a customization that is not an MCP server".
        A session the connection may not see gets the **same** answer, message
        included, as one that does not exist -- a different one would let a
        peer probe which sessions other principals have.

        *resource* must be what the server itself asked for: "`resource` MUST
        still equal that server's advertised `McpAuthRequirement.resource.resource`".
        That is its `authRequired` state, or a tool call of it paused on an
        auth challenge. A server that is not asking for anything has advertised
        nothing, and a token for it is refused rather than parked in the store
        for a challenge that may never come. A **revoke** skips only that last
        test: it hands nothing over, and the server has usually moved on to
        `ready` by the time its token is withdrawn.
        """
        session_uri, customization_id = target
        if session_uri not in self._sessions or not self._may_observe(connection, session_uri):
            raise errors.invalid_params(f"{session_uri!r} is not a session of this host")
        state = self.sequencer.state_of(session_uri)
        if _mcp_server_entry(state, customization_id) is None:
            raise errors.invalid_params(
                f"{customization_id!r} is not an MCP server of {session_uri!r}"
            )
        if revoking:
            return
        if resource not in self._mcp_server_resources(session_uri, customization_id):
            raise errors.invalid_params(
                f"{customization_id!r} did not advertise {resource!r} as the resource it needs"
            )

    def _mcp_server_resources(self, session_uri: str, customization_id: str) -> set[str]:
        """The protected resources this MCP server is asking for right now.

        Read from what the host published, not remembered: the server's
        `authRequired` state (`McpServerAuthRequiredState.resource`), and the
        challenge of any of its tool calls that is parked
        (`ToolCallAuthRequiredState.auth.resource`) -- the two ways a server's
        requirement reaches a client.
        """
        found: set[str] = set()
        server = _mcp_server_state(self.sequencer.state_of(session_uri), customization_id)
        if server is not None and server.get("kind") == "authRequired":
            metadata = server.get("resource")
            identifier = metadata.get("resource") if isinstance(metadata, Mapping) else None
            if isinstance(identifier, str):
                found.add(identifier)
        for request_id in self.pending.ids_of_kind("auth"):
            request = self.pending.get(request_id)
            if (
                request is not None
                and request.session == session_uri
                and request.customization_id == customization_id
                and request.resource is not None
            ):
                found.add(request.resource)
        return found

    async def _resolve_auth_challenges(
        self,
        resource: str,
        scopes: Sequence[str] | None = None,
        *,
        target: tuple[str, str] | None = None,
    ) -> None:
        """Wake every tool call that was paused waiting for THIS credential.

        Resolved on the `authenticate` command rather than on an action, which
        is what makes step-up different from every other suspended request here:
        the resolution arrives as a COMMAND, not through `dispatchAction`. The
        registry does not care -- that is the point of having one.

        Only the calls whose challenge named the pushed resource, and whose
        required scopes the push covers: "It's resolved by the client obtaining
        a token for `auth.resource`", and the reference session checks both
        before resolving (`copilotAgentSession.ts:1756`). Waking everything on
        any push resumed a call blocked on resource B with a token for resource
        A -- across sessions, since the registry is host-global -- and the
        unsatisfied call just failed upstream again and re-challenged.

        A push with a *target* (`authenticate.target`) is narrower still: it
        wakes only the parks of that one MCP server in that session, never a
        sibling server's, never another session's, and never a park that named
        no server. An untargeted push wakes every matching park, as it always
        did, those included.

        The server's own session-level `inputNeeded` entry (`mcp:<id>`) is left
        alone on both paths: it follows the server's state, and the provider
        clears it by publishing the server out of `authRequired`
        (`mcp_server_changed`). Only the woken park's own entry is withdrawn.
        """
        for request_id in list(self.pending.ids_of_kind("auth")):
            request = self.pending.get(request_id)
            if request is None:
                continue
            if target is not None and (
                request.customization_id is None
                or (request.session, request.customization_id) != target
            ):
                continue
            # A park that named no resource stays answerable by any push -- the
            # same anywhere-answerable default a channel-less park gets.
            if request.resource is not None and request.resource != resource:
                continue
            if not scopes_satisfied(
                scopes,
                request.required_scopes,
                unscoped_satisfies_any=self.tokens.unscoped_satisfies_any,
            ):
                continue
            if self.pending.resolve(request_id, RequestOutcome("accept", {"resource": resource})):
                for session in self._sessions.values():
                    await self._retract_input_needed(session, request_id)

    def require_auth(self) -> None:
        """Raise `-32007` if anything the agent needs is still unauthenticated.

        For an embedder to call from a provider hook. The `data` field is a MUST
        -- a client uses it to know *what* to authenticate -- so it is built from
        the advertised resources rather than left empty.
        """
        outstanding = self.tokens.unsatisfied(self._protected_resources())
        if outstanding:
            raise auth_required(outstanding)

    async def notify_auth_required(
        self,
        resource: str | ProtectedResource,
        *,
        reason: AuthRequiredReason = "required",
        channel: str = ROOT_URI,
    ) -> None:
        """Tell subscribers a credential is needed, or has expired.

        *channel* is the root channel unless the credential belongs to one
        session (a targeted grant, `authenticate.target`).

        Ephemeral and explicitly not replayed, so `-32007` on the next command
        is the complete fallback -- a client that missed this still finds out.

        The notification carries the resource's full metadata (0.8.0). A bare
        identifier is resolved against what the agent advertises, so the
        metadata a client receives is the same it saw on `AgentInfo`; one the
        agent never advertised goes out as `{resource}` alone.
        """
        if isinstance(resource, str):
            resource = next(
                (r for r in self._protected_resources() if r.resource == resource),
                ProtectedResource(resource),
            )
        await self.sequencer.notify(
            channel,
            AUTH_REQUIRED_METHOD,
            auth_required_params(resource, channel=channel, reason=reason),
        )

    # ─── telemetry ───────────────────────────────────────────────────────

    async def emit_telemetry(self, signal: str, payload: Mapping[str, Any]) -> None:
        """Publish one OTLP/JSON batch on the channel advertised for `signal`.

        A thin pass-through, deliberately: "payloads on the wire are OTLP/JSON
        values verbatim; AHP only adds the routing envelope". Nothing here
        parses, validates or re-encodes the payload, so this host owes no OTLP
        implementation and cannot corrupt one.

        Ephemeral by design -- "telemetry is not replayed on reconnect" -- so it
        goes out as a notification and never touches the replay log. A signal
        this host did not advertise is dropped: a client that never saw the
        channel on `initialize` has not subscribed to it.
        """
        channel = self.telemetry.get(signal)
        method = _OTLP_METHODS.get(signal)
        if channel is None or method is None:
            return
        await self.sequencer.notify(channel, method, {"channel": channel, "payload": payload})

    # ─── completions ─────────────────────────────────────────────────────

    async def _completions(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Suggest attachments for what the user is typing.

        `CompletionsParams.channel` is documented as "the chat URI", but VS Code
        sends the **session** URI while upstream's own e2e suite sends a chat
        URI -- and the reference host accepts both. So this accepts both too:
        being strict here would break the one client that exists, over a field
        the spec's own implementations disagree about.
        """
        channel = params.get("channel")
        text = params.get("text")
        if not isinstance(channel, str) or not isinstance(text, str):
            raise errors.invalid_params("channel and text are required")
        if not self.policy.may_see_channel(connection.info, channel):
            raise errors.AhpError(-32009, f"Not permitted to observe {channel}")

        chat = channel
        session = self._sessions.get(channel)
        if session is not None:
            chat = session.chat_uri
        elif not any(channel in s.chat_uris for s in self._sessions.values()):
            raise errors.invalid_params(f"{channel} is neither a session nor a chat")

        provider = self._provider_of_channel(chat)
        if not isinstance(provider, Completes):
            return {"items": []}

        offset = params.get("offset")
        kind = params.get("kind")
        items = await provider.complete(
            CompletionRequest(
                kind=kind if isinstance(kind, str) else "",
                chat=chat,
                text=text,
                offset=offset if isinstance(offset, int) else len(text),
            )
        )
        return {"items": [item.to_wire() for item in items]}

    # ─── multi-chat ──────────────────────────────────────────────────────

    def _multichat(self, provider: AgentProvider) -> Mapping[str, Any] | None:
        """`AgentCapabilities.multipleChats`, or ``None``.

        Absent means "clients MUST NOT call `createChat` to open chats beyond
        the default one the session starts with" -- another client MUST that
        only the host can enforce, since a client that ignores it just sends the
        command anyway.
        """
        capability = provider.agent.capabilities.get("multipleChats")
        return capability if isinstance(capability, Mapping) else None

    # ─── customizations ──────────────────────────────────────────────────

    async def _replace_customizations(
        self, session: _Session, customizations: Sequence[Mapping[str, Any]]
    ) -> None:
        """Publish a provider's customization tree without wiping anyone else's.

        `session/customizationsChanged` is a full replacement of the ONE list
        `SessionState.customizations` holds -- and that list is not only the
        provider's. The host upserts a client's published plugin into it
        (`expand_client_plugin`) and an automation run's captured copies, and
        `session/customizationToggled` writes the user's decisions onto its
        entries. A provider republishing its own tree (a plugin installed, an
        MCP server added) used to erase all three: the client's plugins were
        gone until it republished with a NEW nonce, a run lost the plugins its
        automation saved, and every switch the user had flipped snapped back
        on in state while the agent had been told it was off.

        So the provider's list is merged, not trusted as the whole:

        * entries the host contributed (above, or published now by an active
          client, or served from a captured copy) and that the provider's list
          does not name are kept, after the provider's own;
        * an entry the provider names keeps the session's current enablement
          -- `enablement` on a plugin or MCP server, `enabled` on a child --
          when the provider's entry leaves the field out. A field it states
          wins: the provider may know better (settings changed elsewhere).
          A directory's `enabled` is required, so the provider always states
          it.
        """
        state = self.sequencer.state_of(session.uri)
        current = state.get("customizations") if isinstance(state, Mapping) else None
        current_list = (
            [c for c in current if isinstance(c, Mapping)] if isinstance(current, list) else []
        )
        by_id = {c["id"]: c for c in current_list if isinstance(c.get("id"), str)}
        merged: list[Any] = [
            _keep_decisions(entry, by_id.get(entry.get("id")))
            if isinstance(entry, Mapping)
            else entry
            for entry in customizations
        ]
        named = {entry.get("id") for entry in customizations if isinstance(entry, Mapping)}
        contributed = self._contributed_customizations(session, state)
        merged.extend(
            dict(entry)
            for entry in current_list
            if entry.get("id") in contributed and entry.get("id") not in named
        )
        await self.sequencer.publish(
            session.uri, {"type": "session/customizationsChanged", "customizations": merged}
        )

    def _contributed_customizations(self, session: _Session, state: Any) -> set[str]:
        """Top-level ids in the session's list that are not the provider's.

        What the host recorded itself, plus what it can still tell from state
        after a restart lost that record: every plugin an active client
        publishes, and every entry served from an automation's captured copy.
        """
        found = set(session.contributed_customizations)
        clients = state.get("activeClients") if isinstance(state, Mapping) else None
        for client in clients if isinstance(clients, list) else []:
            published = client.get("customizations") if isinstance(client, Mapping) else None
            for entry in published if isinstance(published, list) else []:
                if isinstance(entry, Mapping) and isinstance(entry.get("id"), str):
                    found.add(entry["id"])
        current = state.get("customizations") if isinstance(state, Mapping) else None
        for entry in current if isinstance(current, list) else []:
            uri = entry.get("uri") if isinstance(entry, Mapping) else None
            if (
                isinstance(uri, str)
                and uri.startswith(COPY_SCHEME)
                and isinstance(entry.get("id"), str)
            ):
                found.add(entry["id"])
        return found

    # ─── telling the agent which chats exist (`HostsChats`) ──────────────

    def _chat_context(
        self,
        session: _Session,
        chat: str,
        state: Mapping[str, Any],
        *,
        restored: bool = False,
        moved_from: str | None = None,
    ) -> ChatContext:
        """What `HostsChats.chat_opened` is told about *chat*, from its state.

        From STATE rather than from the `createChat` params, so a chat being
        created and one replayed after a restart are described the same way.
        A fork's turns are its own copied prefix (through the origin turn); a
        side chat's are its source's, which it does not hold -- best effort
        either way: a prefix truncated away, or a source since disposed,
        resolves to none.
        """
        raw = state.get("origin")
        origin = dict(raw) if isinstance(raw, Mapping) else None
        fork = side = None
        source = origin.get("chat") if origin is not None else None
        turn_id = origin.get("turnId") if origin is not None else None
        if origin is not None and isinstance(source, str) and isinstance(turn_id, str):
            if origin.get("kind") == "fork":
                fork = ForkedFrom(
                    session_uri=session.uri,
                    turns=tuple(_turns_through(state.get("turns"), turn_id)),
                    chat_uri=source,
                    turn_id=turn_id,
                )
            elif origin.get("kind") == "sideChat":
                owner = self._session_for(source)
                source_state = self.sequencer.state_of(source)
                source_turns = (
                    source_state.get("turns") if isinstance(source_state, Mapping) else None
                )
                side = ForkedFrom(
                    session_uri=owner.uri if owner is not None else session.uri,
                    turns=tuple(_turns_through(source_turns, turn_id)),
                    chat_uri=source,
                    turn_id=turn_id,
                )
        directories = state.get("workingDirectories")
        return ChatContext(
            session_uri=session.uri,
            chat_uri=chat,
            origin=origin,
            fork=fork,
            side_chat=side,
            # `None` and `[]` mean different things -- inherit the session's
            # set, versus no folder access at all -- so absence is kept.
            working_directories=(
                tuple(d for d in directories if isinstance(d, str))
                if isinstance(directories, list)
                else None
            ),
            restored=restored,
            moved_from=moved_from,
        )

    async def _open_chat(
        self,
        session: _Session,
        context: ChatContext,
        *,
        refusable: bool = False,
        agent: AgentSession | None = None,
    ) -> None:
        """Tell the session's agent a chat exists, if it hosts chats.

        *refusable* is `createChat`: the provider may refuse the chat, and its
        exception becomes the command's error -- an `AhpError` as raised, so
        a provider can say `PermissionDenied`, anything else `InternalError`.
        Everywhere else the chat already exists, so a raise is only logged.
        """
        # *agent* is for a chat not routed yet (a foreign chat being created).
        agent = agent if agent is not None else self._agent_for(session, context.chat_uri)
        if not isinstance(agent, HostsChats):
            return
        try:
            await agent.chat_opened(context)
        except errors.AhpError:
            if refusable:
                raise
            _log.exception("chat_opened failed for %s", context.chat_uri)
            return
        except Exception as exc:
            if refusable:
                raise errors.internal_error(
                    f"the agent could not open the chat: {type(exc).__name__}: {exc}"
                ) from exc
            _log.exception("chat_opened failed for %s", context.chat_uri)
            return
        session.opened_chats.add(context.chat_uri)

    async def _close_chat(self, session: _Session, chat: str) -> None:
        """Tell the session's agent a chat it was told about is gone from it."""
        agent = self._agent_for(session, chat)
        if chat not in session.opened_chats:
            return
        session.opened_chats.discard(chat)
        if not isinstance(agent, HostsChats):
            return
        try:
            await agent.chat_closed(chat)
        except Exception:
            _log.exception("chat_closed failed for %s", chat)

    async def _attach_agent(self, session: _Session, agent: AgentSession) -> None:
        """Make *agent* the session's agent, and tell it which chats exist.

        Every chat but the default one, in catalogue order, with
        ``restored=True``: they existed before this agent session did -- a
        restored session after a host restart, or a chat a client created
        while bring-up was still running. Worker chats are included; the
        agent that opened them is gone.

        Then each chat's config overlay (1.1.0), default chat included: it lives
        in chat state, which outlives the agent, so one that comes up later is
        told exactly what a client changing it would have told it.
        """
        # Only what this agent hosts: a guest's chats keep their own record.
        native = {c for c in session.chat_uris if c not in session.chat_providers}
        session.opened_chats -= native
        session.undelivered_chats -= native
        session.agent_session = agent
        if isinstance(agent, HostsChats):
            order = self._catalogue_order(session)
            chats = [c for c in order if c in native] + sorted(native - set(order))
            for chat in chats:
                if chat == session.chat_uri or chat in session.opened_chats:
                    continue
                state = self.sequencer.state_of(chat)
                if not isinstance(state, Mapping):
                    continue
                await self._open_chat(
                    session, self._chat_context(session, chat, state, restored=True)
                )
        for chat in sorted(native):
            # Every chat that has a config, even an empty one: an empty `values`
            # now means "all defaults", not "follow the session".
            await self._tell_chat_config(session, chat)

    async def _rollback_chat(self, session: _Session, chat: str) -> None:
        """Undo a chat registered a moment ago and never announced."""
        await self._close_chat(session, chat)
        session.chat_uris.discard(chat)
        session.provider_chats.discard(chat)
        session.opened_chats.discard(chat)
        session.undelivered_chats.discard(chat)
        await self._forget_foreign_chat(session, chat)
        session.origin_turns.pop(chat, None)
        await self.sequencer.drop_channel(chat)
        self._channel_dropped(chat)

    async def _create_chat(self, connection: Connection, params: Mapping[str, Any]) -> None:
        """Open a second chat in a session.

        The chat URI is **client-chosen**, which contradicts `chat-channel.md:71`
        ("the server allocates the chat URI"). The types say client-chosen
        (`CreateChatParams.chat`), the reference host implements client-chosen,
        and VS Code's client sends one -- so three implementations agree against
        one sentence of prose. Recorded as an upstream question in
        `docs/roadmap.md` section 11.

        Returns ``None`` -- `result: null` per the CommandMap, see
        `_create_terminal`.
        """
        session_uri = params.get("channel")
        chat_uri = params.get("chat")
        if not isinstance(session_uri, str) or not isinstance(chat_uri, str):
            raise errors.invalid_params("channel and chat are required")
        session = self._sessions.get(session_uri)
        if session is None:
            raise errors.session_not_found(session_uri)
        if not self._may_modify(connection, session_uri):
            raise errors.AhpError(-32009, f"Not permitted to modify {session_uri}")

        if params.get("provider") is not None and not self.multiple_chat_providers:
            # "Requires `InitializeResult.multipleChatProviders`": a client MUST NOT
            # send it without, and only the host can enforce that.
            raise errors.invalid_params("this host does not advertise multipleChatProviders")

        source = params.get("source")
        # Which agent the chat runs on, and every capability check below reads
        # THAT agent ("Agent capability checks for this request use the chat's agent").
        chat_provider = self._chat_provider_for(session, params.get("provider"), source)
        foreign = chat_provider != session.provider_id
        capability = self._multichat(self.providers[chat_provider])
        if capability is None:
            raise errors.invalid_params(
                "this agent does not advertise multipleChats"
                if not foreign
                else f"the {chat_provider} agent does not advertise multipleChats"
            )
        if self.sequencer.has_channel(chat_uri):
            # `AlreadyExists` (-32010), not `SessionAlreadyExists` (-32003) --
            # the same reasoning as `_create_terminal`: -32003 is "a session
            # with the given URI already exists" and the shared helper's
            # message says "Session", on a URI that names no session.
            raise errors.AhpError(
                AHP_ERROR_CODES["AlreadyExists"], f"Channel already exists: {chat_uri}"
            )

        origin = self._chat_origin(session, capability, source)
        directories = self._chat_working_directories(session, params, source, chat_provider)

        created_at = now_iso()
        # 1.1.0: "a client-selected initial display title for the target chat".
        # Optional, with no naming mandate, so anything blank falls back.
        title = params.get("title")
        state: dict[str, Any] = {
            "resource": chat_uri,
            "title": title if isinstance(title, str) and title.strip() else _DEFAULT_CHAT_TITLE,
            "status": _STATUS_IDLE,
            "modifiedAt": created_at,
            # A forked CHAT inherits the source chat's transcript, exactly as a
            # forked SESSION does; a side chat does not, because its whole
            # point is a separate conversation that the client seeds with its
            # own context. `_chat_origin` has already validated the turn id.
            "turns": (
                self._copy_turns(origin["chat"], origin.get("turnId"))
                if origin is not None and origin["kind"] == "fork"
                else []
            ),
        }
        if origin is not None:
            state["origin"] = origin
        if directories is not None:
            state["workingDirectories"] = list(directories)
        if foreign:
            # Identity, reported only when it differs from the session's.
            state["provider"] = chat_provider
            config = await self._foreign_chat_config(
                chat_provider, session, origin["chat"] if origin is not None else None
            )
            if config is not None:
                state["config"] = config
        else:
            self._seed_chat(
                state,
                self.sequencer.state_of(session_uri),
                origin["chat"] if origin is not None else None,
            )

        initial = params.get("initialMessage")
        if isinstance(initial, Mapping):
            # The same acceptance rules as a dispatched message: an unknown
            # chat or `endTurn` refused, an absent one pinned.
            refused = self._chat_attachment_rejection(connection, initial)
            if refused is not None:
                raise errors.invalid_params(refused)
            initial = self._pin_chat_attachments(initial)

        # The provider hears about the chat BEFORE it exists, so it can refuse
        # it with nothing created -- no channel, no catalogue entry, no turn.
        # A restored session's agent is resumed for this: it is the one that
        # will run the chat's turns, and it is the only one that can say no.
        # Only once the session is `ready`: during bring-up the agent is still
        # being CREATED, and resuming one beside it would start two. A chat
        # created then is announced when bring-up attaches the agent.
        lifecycle = self.sequencer.state_of(session.uri)
        if isinstance(lifecycle, Mapping) and lifecycle.get("lifecycle") == "ready":
            await self._resume_if_restored(session)
        # The chat's agent: the session's, or a guest made (or found) for it. The
        # route (`chat_providers`) is recorded only once the chat is registered, so a
        # URI collision cannot overwrite the other chat's.
        hosted_on: AgentSession | None = None
        guest_made = False
        reserved = False
        try:
            if foreign:
                hosted_on, guest_made = await self._ensure_guest(
                    session, chat_provider, chat_uri, state
                )
                reserved = True
            if not guest_made:
                await self._open_chat(
                    session,
                    self._chat_context(session, chat_uri, state),
                    refusable=True,
                    agent=hosted_on,
                )
        except BaseException:
            if reserved:
                await self._release_guest(session, chat_provider, reserved=True)
            raise
        if self._sessions.get(session_uri) is not session:
            # Disposed while the provider was being asked.
            if reserved:
                await self._release_guest(session, chat_provider, reserved=True)
            raise errors.session_not_found(session_uri)
        if self.sequencer.has_channel(chat_uri):
            # A concurrent `createChat` took the URI meanwhile. Nothing was
            # created by this one. Not `chat_closed`: the URI now names the
            # chat the other call created, which the agent must keep.
            if reserved:
                await self._release_guest(session, chat_provider, reserved=True)
            raise errors.AhpError(
                AHP_ERROR_CODES["AlreadyExists"], f"Channel already exists: {chat_uri}"
            )
        if foreign:
            session.chat_providers[chat_uri] = chat_provider
            # The route now holds the guest.
            self._unreserve_guest(session, chat_provider)
            if guest_made:
                # The guest was created FOR this chat (its context's `chat_uri`),
                # so it needs no `chat_opened`; disposing the chat still closes it.
                session.opened_chats.add(chat_uri)
        await self.sequencer.register_channel(chat_uri, state, "chat")
        self._channel_created(connection, chat_uri, session=session_uri)
        session.chat_uris.add(chat_uri)
        # Before the catalogue announces it, so no client can start a turn on a
        # chat whose agent has not yet heard what it may do.
        if not await self._tell_chat_config(session, chat_uri):
            # Fail closed: nothing of the chat survives, as for a refused open.
            await self._rollback_chat(session, chat_uri)
            raise errors.internal_error(
                "the agent could not be given the chat's config, so the chat was not created"
            )

        session.published_chats[chat_uri] = {
            "title": state["title"],
            "status": _STATUS_IDLE,
            "modifiedAt": created_at,
        }
        await self.sequencer.publish(
            session_uri,
            {
                "type": "session/chatAdded",
                "summary": _with_origin(
                    {
                        "resource": chat_uri,
                        "title": state["title"],
                        "status": _STATUS_IDLE,
                        "modifiedAt": created_at,
                    },
                    origin,
                    chat_provider if foreign else None,
                ),
            },
        )
        self._audit("chat.created", connection, channel=chat_uri)

        if isinstance(initial, Mapping):
            # Delivered as an ordinary turn, so the whole turn machinery --
            # sequencing, the suspending primitive, cancellation -- applies to a
            # forked chat exactly as it does to the default one.
            started = {
                "type": "chat/turnStarted",
                "turnId": f"t-{uuid.uuid4()}",
                "startedAt": created_at,
                "message": dict(initial),
            }
            await self.sequencer.publish(chat_uri, started)
            # The action it just published, NOT a stub. `TurnRunner.run` reads
            # `turnId` off what it is handed and returns on its first line when
            # it is absent -- so a chat created with an `initialMessage` sat at
            # `activeTurn` forever with the agent never having seen the message,
            # and every later `chat/turnStarted` was rejected as "a turn is
            # already active". Wedged from birth, and silently: `createChat`
            # answered `{}`.
            await self._react(chat_uri, started, connection)
        await self._mirror_summary(session)
        return

    def _chat_provider_for(self, session: _Session, requested: Any, source: Any) -> str:
        """The provider id a new chat runs on, validated (AHP 1.1.0 `createChat.provider`).

        Absent means the session's provider. A fork or side chat continues its
        source chat's history, so it always uses the source chat's agent: absent
        means that agent, and a different value is rejected. A provider must be
        one of this host's agents; whether its agent advertises `multipleChats`
        is the caller's capability check, made against the agent returned here.
        """
        source_agent: str | None = None
        if isinstance(source, Mapping):
            source_chat = source.get("chat")
            if isinstance(source_chat, str) and source_chat in session.chat_uris:
                source_agent = self._agent_of(session, source_chat)
        if requested is None:
            return source_agent or session.provider_id
        if not isinstance(requested, str):
            raise errors.invalid_params("provider must be a string")
        if requested not in self.providers:
            raise errors.invalid_params(f"no agent {requested!r} on this host")
        if source_agent is not None and requested != source_agent:
            raise errors.invalid_params(
                f"a fork or side chat runs on its source chat's agent ({source_agent!r}), "
                f"not {requested!r}"
            )
        return requested

    def _all_agents(self, session: _Session) -> list[AgentSession]:
        """The session's own agent session and every guest: for what is session-wide."""
        agents: list[AgentSession] = []
        if session.agent_session is not None:
            agents.append(session.agent_session)
        agents.extend(session.guests.values())
        return agents

    async def _dispose_agent(self, agent: AgentSession, session_uri: str) -> None:
        """`disposed()` (the conversation is deleted, not just closed), then `aclose()`."""
        if isinstance(agent, DisposesSessions):
            try:
                await agent.disposed()
            except Exception:
                _log.exception("disposed() failed for %s", session_uri)
        with contextlib.suppress(Exception):
            await agent.aclose()

    async def _forget_foreign_chat(self, session: _Session, chat: str) -> None:
        """Drop a disposed chat's routing; close its guest if it was the guest's last chat."""
        provider = session.chat_providers.pop(chat, None)
        if provider is not None:
            await self._release_guest(session, provider)

    def _unreserve_guest(self, session: _Session, provider: str) -> None:
        left = session.guest_pending.get(provider, 0) - 1
        if left > 0:
            session.guest_pending[provider] = left
        else:
            session.guest_pending.pop(provider, None)

    async def _release_guest(
        self, session: _Session, provider: str, *, reserved: bool = False
    ) -> None:
        """Close and drop *provider*'s guest when nothing of the session uses it any more.

        Uses are the chats routed to it and the creates in flight that found or made it
        (`_ensure_guest` reserves it for them); *reserved* gives back the caller's own.
        """
        if reserved:
            self._unreserve_guest(session, provider)
        if provider in session.chat_providers.values() or session.guest_pending.get(provider):
            return
        guest = session.guests.pop(provider, None)
        # What it persisted described the chats it just lost; a later guest on this
        # provider is a new agent, not that one coming back.
        session.guest_resume.pop(provider, None)
        if guest is not None:
            await self._dispose_agent(guest, session.uri)

    def _guest_context(
        self,
        session: _Session,
        provider_id: str,
        chat: str,
        chat_state: Mapping[str, Any],
        *,
        resume: bool = False,
    ) -> AgentSessionContext:
        """The `AgentSessionContext` of a guest whose first chat is *chat*.

        The session's URI, working directories and publisher; the chat's own
        values as `config`, because a guest has no session-level config. Only a
        resumed guest (*resume*) is handed what its provider persisted; a new one
        starts clean.
        """
        state = self.sequencer.state_of(session.uri)
        state = state if isinstance(state, Mapping) else {}
        folders = state.get("workingDirectories")
        config = chat_state.get("config")
        values = config.get("values") if isinstance(config, Mapping) else None
        return AgentSessionContext(
            publisher=session.publisher,
            session_uri=session.uri,
            chat_uri=chat,
            provider_id=provider_id,
            working_directories=tuple(f for f in folders or () if isinstance(f, str)),
            config=dict(values) if isinstance(values, Mapping) else {},
            resume_state=session.guest_resume.get(provider_id) if resume else None,
            principal=session.principal,
        )

    def _foreign_chats_of(self, session: _Session, provider_id: str) -> list[str]:
        """Chats routed to *provider_id*, in catalogue order (any not listed last)."""
        mine = {c for c, p in session.chat_providers.items() if p == provider_id}
        order = self._catalogue_order(session)
        return [c for c in order if c in mine] + sorted(mine - set(order))

    async def _attach_guest_chats(
        self, session: _Session, provider_id: str, guest: AgentSession, first: str
    ) -> None:
        """Tell a guest that came up late about the chats it missed, then their config.

        *first* is the chat its context names; every other foreign chat of the
        provider is announced as ``restored``, as `_attach_agent` does for the
        session's own agent.
        """
        chats = self._foreign_chats_of(session, provider_id)
        session.opened_chats.difference_update(chats)
        session.undelivered_chats.difference_update(chats)
        if first in chats:
            session.opened_chats.add(first)
        for chat in chats:
            if chat == first:
                continue
            state = self.sequencer.state_of(chat)
            if isinstance(state, Mapping):
                await self._open_chat(
                    session,
                    self._chat_context(session, chat, state, restored=True),
                    agent=guest,
                )
        for chat in chats:
            await self._tell_chat_config(session, chat)

    def _reserve_guest(self, session: _Session, provider: str) -> None:
        session.guest_pending[provider] = session.guest_pending.get(provider, 0) + 1

    async def _ensure_guest(
        self, session: _Session, provider_id: str, chat: str, chat_state: Mapping[str, Any]
    ) -> tuple[AgentSession, bool]:
        """The guest agent session for *provider_id*, made for *chat* if there is none.

        Returns it and whether this call made it (a caller that then fails to
        create the chat closes a guest it made, and leaves one it found). The first
        foreign chat of a provider creates the guest through ``create_session`` with
        a context whose ``chat_uri`` is that chat (`_guest_context`). Later chats are
        opened on it through `HostsChats`, as the session's own agent hosts its extra
        chats. A restored session's guest is resumed first (`_resume_guest`), so the
        chats it already had keep their conversation.
        """
        async with session.guest_lock:
            existing = session.guests.get(provider_id)
            if existing is not None:
                self._reserve_guest(session, provider_id)
                return existing, False
            if self._foreign_chats_of(session, provider_id):
                resumed = await self._resume_guest_locked(session, provider_id)
                if resumed is not None:
                    self._reserve_guest(session, provider_id)
                    return resumed, False
            context = self._guest_context(session, provider_id, chat, chat_state)
            try:
                guest = await self.providers[provider_id].create_session(context)
            except errors.AhpError:
                raise
            except Exception as exc:
                raise errors.internal_error(
                    f"the {provider_id} agent could not start: {type(exc).__name__}: {exc}"
                ) from exc
            session.guests[provider_id] = guest
            self._reserve_guest(session, provider_id)
            # Chats a restored session already had on this provider (when it could
            # not be resumed) are announced on the fresh agent.
            try:
                await self._attach_guest_chats(session, provider_id, guest, first=chat)
            except BaseException:
                # Nobody was given the guest, so nobody else will close it.
                await self._release_guest(session, provider_id, reserved=True)
                raise
            return guest, True

    async def _resume_guest(self, session: _Session, provider_id: str) -> None:
        """Give a restored guest its agent back, on the first use of one of its chats.

        The counterpart of `_resume_if_restored`: the provider gets what it
        persisted (`StoredSession.guest_resume_states`) and its first chat in the
        catalogue as the context's ``chat_uri``; the rest are announced as restored.
        Failing leaves the chat without an agent, and its turns fail.
        """
        async with session.guest_lock:
            await self._resume_guest_locked(session, provider_id)

    async def _resume_guest_locked(
        self, session: _Session, provider_id: str
    ) -> AgentSession | None:
        existing = session.guests.get(provider_id)
        if existing is not None:
            return existing
        provider = self.providers.get(provider_id)
        chats = self._foreign_chats_of(session, provider_id)
        if not isinstance(provider, ResumableAgentProvider) or not chats:
            return None
        first = chats[0]
        first_state = self.sequencer.state_of(first)
        try:
            guest = await provider.resume_session(
                self._guest_context(
                    session,
                    provider_id,
                    first,
                    first_state if isinstance(first_state, Mapping) else {},
                    resume=True,
                )
            )
        except Exception:
            _log.exception("could not resume the %s guest of %s", provider_id, session.uri)
            return None
        session.guests[provider_id] = guest
        await self._attach_guest_chats(session, provider_id, guest, first=first)
        return guest

    async def _foreign_chat_config(
        self, provider_id: str, session: _Session, source_chat: str | None
    ) -> dict[str, Any] | None:
        """`ChatState.config` for a chat on an agent other than its session's.

        The session's config describes the session's agent, so none of it applies:
        the chat carries its own `schema` -- the foreign agent's resolved
        properties, `chatMutable` ones only -- and their defaults as `values`. A
        fork or side chat copies its (foreign) source's config instead. ``None``
        when the agent has no config to offer; such a chat has no config at all
        (`effective_schema` does not fall back to the session's for it).
        """
        if source_chat is not None:
            source = self.sequencer.state_of(source_chat)
            config = source.get("config") if isinstance(source, Mapping) else None
            return copy.deepcopy(dict(config)) if isinstance(config, Mapping) else None
        provider = self.providers[provider_id]
        if not isinstance(provider, ConfiguresSessions):
            return None
        state = self.sequencer.state_of(session.uri)
        folders = state.get("workingDirectories") if isinstance(state, Mapping) else None
        first = next((f for f in folders or () if isinstance(f, str)), None)
        try:
            resolved = await provider.resolve_config(
                ConfigRequest(provider=provider_id, working_directory=first, values={})
            )
        except Exception as exc:
            raise errors.internal_error(
                f"the {provider_id} agent could not describe its config: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if not resolved.properties:
            return None
        return foreign_chat_config(resolved.properties)

    def _chat_origin(
        self, session: _Session, capability: Mapping[str, Any], source: Any
    ) -> dict[str, Any] | None:
        """Validate `source` and turn it into the new chat's `origin`.

        Each mode has its own capability sub-flag, and "clients MUST only
        request `kind: 'fork'` when the selected agent advertises
        `capabilities.multipleChats.fork'" -- a client MUST, so the host checks
        it.
        """
        if not isinstance(source, Mapping):
            return None
        kind = source.get("kind")
        if kind not in ("fork", "sideChat"):
            raise errors.invalid_params(f"unknown chat source {kind!r}")
        flag = "fork" if kind == "fork" else "sideChat"
        if not capability.get(flag):
            raise errors.invalid_params(f"this agent does not advertise multipleChats.{flag}")

        source_chat = source.get("chat")
        if not isinstance(source_chat, str) or source_chat not in session.chat_uris:
            # "The source chat MUST belong to this session."
            raise errors.invalid_params("source chat does not belong to this session")

        origin: dict[str, Any] = {"kind": kind, "chat": source_chat}
        turn_id = source.get("turnId")
        if not isinstance(turn_id, str):
            # Required on BOTH source forms and on both `ChatOrigin` variants
            # that carry a chat (`commands.schema.json` ForkChatSource /
            # SideChatSource `required`, `state.schema.json` ChatOrigin
            # `required`). Accepting a source without one meant publishing a
            # `ChatOrigin` that fails the state schema -- so the whole
            # `Snapshot.state` union fails for every client that validates,
            # over a field the client simply forgot to send.
            raise errors.invalid_params("source.turnId is required")
        # Validated, not just copied. Publishing an origin that names a turn the
        # source chat does not have claims a provenance that never existed, and
        # nothing downstream ever checks it -- the same class of silent lie as a
        # fork that copies nothing and reports success.
        self._copy_turns(source_chat, turn_id)
        origin["turnId"] = turn_id
        selection = source.get("selection")
        if kind == "sideChat" and selection is not None:
            # "The host MUST snapshot and preserve this exact selection when it
            # accepts `createChat`; later source-turn deltas do not alter it."
            # Copied, therefore, never referenced -- and checked first, because
            # "preserve this exact selection" is what makes an unvalidated one
            # permanent: `{"text": ""}` and `{"text": 123}` were stored verbatim
            # into a `SideChatSelection` whose `text` is required and whose spec
            # says "MUST be non-empty".
            origin["selection"] = _side_chat_selection(selection)
        return origin

    def _chat_working_directories(
        self,
        session: _Session,
        params: Mapping[str, Any],
        source: Any,
        provider_id: str | None = None,
    ) -> Sequence[str] | None:
        """The chat's directory subset, validated against the session's set."""
        if isinstance(source, Mapping) and source.get("kind") == "fork":
            # "Forked chats inherit the source chat's `workingDirectories`; this
            # field is ignored for forks."
            return None
        requested = params.get("workingDirectories")
        if requested is None:
            return None
        agent = self.providers.get(provider_id or session.provider_id, self._provider_of(session))
        if self._multiroot(agent) is None:
            raise errors.invalid_params("this agent does not advertise multipleWorkingDirectories")
        state = self.sequencer.state_of(session.uri)
        owned = state.get("workingDirectories") if isinstance(state, Mapping) else None
        owned = owned if isinstance(owned, list) else []
        subset = [d for d in requested if isinstance(d, str)]
        for directory in subset:
            if directory not in owned:
                # "Every entry MUST be present in the owning session's
                # `workingDirectories`; the server MUST reject any entry that is
                # not." Without this a chat names a filesystem root the session
                # was never granted.
                raise errors.invalid_params(f"{directory} is not a session working directory")
        return subset

    async def _dispose_chat(self, connection: Connection, params: Mapping[str, Any]) -> None:
        """Dispose one chat.

        `DisposeChatParams` carries only `channel`, so the channel IS the chat --
        note that `chat-channel.md` says "the protocol does not currently expose
        a `disposeChat` command" while the types, the message map and the
        reference host all define it. Same contradiction as `createChat`, same
        resolution: three implementations against one sentence.

        Returns ``None`` -- `result: null` per the CommandMap, see
        `_create_terminal`.
        """
        chat_uri = params.get("channel")
        if not isinstance(chat_uri, str):
            raise errors.invalid_params("channel is required")
        session = next((s for s in self._sessions.values() if chat_uri in s.chat_uris), None)
        if session is None:
            raise errors.AhpError(-32008, f"No such chat: {chat_uri}")
        if not self._may_modify(connection, chat_uri):
            raise errors.AhpError(-32009, f"Not permitted to dispose {chat_uri}")
        if chat_uri == session.chat_uri:
            # The default chat is the session. Disposing it would leave a
            # session with no `defaultChat`, which every client reads.
            raise errors.invalid_params("the default chat cannot be disposed")

        # Before the channel goes: a turn running in this chat has nowhere to
        # publish once it is dropped, and it holds the provider. Dropping the
        # channel underneath it left the agent still working on a chat nobody
        # can see, and -- worse -- left any confirmation it was parked on
        # advertised in `session/inputNeeded`, pinning the SESSION at
        # `InputNeeded` with a request that can never be answered because the
        # channel it must be answered on no longer exists. Cancelling first
        # ends the turn's pending scope, which is what retracts those entries
        # (`_run_turn`'s finally).
        await self._abandon_deliveries({chat_uri}, "the automation's chat was disposed")
        await self._finish_reasoning(chat_uri)
        await self._cancel_turn(session, chat_uri, "chat disposed")
        # And SAID so, on the channel, while it still exists. Cancelling the
        # task ends the turn for the host; a subscribed client learns nothing
        # from a channel that simply stops, and waits for a terminal action
        # that is never coming.
        await self._end_stranded_turn(session, chat_uri)
        # Told once its turn is down and while the channel still exists, so a
        # provider tearing down the chat's conversation is not racing a turn
        # still publishing into it.
        await self._close_chat(session, chat_uri)

        session.chat_uris.discard(chat_uri)
        session.published_chats.pop(chat_uri, None)
        session.chat_changes.pop(chat_uri, None)
        session.origin_turns.pop(chat_uri, None)
        await self._forget_foreign_chat(session, chat_uri)
        await self.sequencer.publish(session.uri, {"type": "session/chatRemoved", "chat": chat_uri})
        # "When a chat ends, its chat-scoped changesets implicitly become
        # un-subscribable" -- said with `changeset/cleared` first, as session
        # teardown does, so a subscriber sees an end rather than a stall.
        await self._drop_changesets(
            session, [u for u, c in session.changeset_chats.items() if c == chat_uri]
        )
        await self._drop_provider_terminals(session, chat_uri)
        await self._remove_canvases(session, chat_uri)
        await self.sequencer.drop_channel(chat_uri)
        self._channel_dropped(chat_uri)
        self._audit("chat.disposed", connection, channel=chat_uri)
        await self._mirror_summary(session)
        return

    # ─── moving chats (1.0.0) ────────────────────────────────────────────

    def _chat_entry(self, session: _Session, chat: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """A full `ChatSummary` for *chat*, and the projection `published_chats` keeps.

        Built from the chat channel itself, so an entry restated in another
        session -- a moved chat -- carries everything it had, `origin`
        included, rather than a freshly minted one's defaults.
        """
        state = self.sequencer.state_of(chat)
        state = state if isinstance(state, Mapping) else {}
        projected = {key: state[key] for key in _CHAT_SUMMARY_FIELDS if state.get(key) is not None}
        if chat in session.chat_changes:
            projected["changes"] = session.chat_changes[chat]
        projected.setdefault("title", _DEFAULT_CHAT_TITLE)
        projected.setdefault("status", _STATUS_IDLE)
        projected.setdefault("modifiedAt", session.created_at)
        entry: dict[str, Any] = {"resource": chat}
        if isinstance(state.get("origin"), Mapping):
            entry["origin"] = dict(state["origin"])
        if isinstance(state.get("provider"), str):
            entry["provider"] = state["provider"]
        entry.update(projected)
        return entry, projected

    def _chat_parent(self, session: _Session, chat: str) -> str | None:
        """The chat *chat* hangs under in the host's hierarchy, if any.

        Side chats and tool-spawned chats belong to the chat that made them,
        and move with it; a fork is a peer. Derived from the immutable
        `ChatOrigin`, so it survives a restart without being stored -- and a
        parent that has since been disposed leaves the child top-level.
        """
        state = self.sequencer.state_of(chat)
        origin = state.get("origin") if isinstance(state, Mapping) else None
        if not isinstance(origin, Mapping) or origin.get("kind") not in ("sideChat", "tool"):
            return None
        parent = origin.get("chat")
        return parent if isinstance(parent, str) and parent in session.chat_uris else None

    def _descendants(self, session: _Session, chat: str) -> list[str]:
        """Every chat under *chat*, breadth first, in catalogue order."""
        found: list[str] = []
        frontier = [chat]
        while frontier:
            parent = frontier.pop(0)
            for entry in self._catalogue_order(session):
                if (
                    entry not in found
                    and entry != chat
                    and self._chat_parent(session, entry) == parent
                ):
                    found.append(entry)
                    frontier.append(entry)
        return found

    def _catalogue_order(self, session: _Session) -> list[str]:
        state = self.sequencer.state_of(session.uri)
        chats = state.get("chats") if isinstance(state, Mapping) else None
        return (
            [
                entry["resource"]
                for entry in chats
                if isinstance(chats, list)
                if isinstance(entry, Mapping) and isinstance(entry.get("resource"), str)
            ]
            if isinstance(chats, list)
            else []
        )

    def _movable(self, session: _Session, chat: str) -> bool:
        """`ChatState.movable`: "A chat referenced by its owning session's
        `defaultChat` MUST NOT be movable" -- and a descendant moves only with
        the chat it belongs to, never on its own."""
        return chat != session.chat_uri and self._chat_parent(session, chat) is None

    async def _move_chat(self, connection: Connection, params: Mapping[str, Any]) -> Any:
        """`moveChat` (1.0.0): reorder within a session, or transfer a chat.

        Validated whole before anything changes, in the spec's order: the
        source exists and is movable, the destination and anchor resolve, and
        the source does not anchor itself. A same-session move only reorders
        the catalogue. A cross-session or `newSession` move takes the chat and
        its side and tool chats with it, and needs the provider's consent
        (`TransfersChats`), since a turn on a moved chat runs on another
        session's agent.
        """
        chat_uri = params.get("channel")
        if not isinstance(chat_uri, str):
            raise errors.invalid_params("channel is required")
        destination = params.get("destination")
        if not isinstance(destination, Mapping) or not isinstance(destination.get("kind"), str):
            raise errors.invalid_params("destination with a kind is required")
        source = next((s for s in self._sessions.values() if chat_uri in s.chat_uris), None)
        if source is None:
            raise errors.AhpError(-32008, f"No such chat: {chat_uri}")
        if not self._may_modify(connection, chat_uri):
            raise errors.AhpError(-32009, f"Not permitted to move {chat_uri}")
        if not self._movable(source, chat_uri):
            raise errors.AhpError(-32009, f"{chat_uri} is not movable")

        kind = destination["kind"]
        if kind == "newSession":
            created = await self._move_to_new_session(connection, source, chat_uri)
            return {"session": created.uri}
        if kind != "session":
            raise errors.invalid_params(f"unsupported destination kind {kind!r}")

        target_uri = destination.get("session")
        if not isinstance(target_uri, str):
            raise errors.invalid_params("destination.session is required")
        target = self._sessions.get(target_uri)
        if target is None:
            raise errors.session_not_found(target_uri)
        if not self._may_modify(connection, target_uri):
            raise errors.AhpError(-32009, f"Not permitted to move a chat into {target_uri}")
        after = destination.get("after")
        if after is not None:
            if not isinstance(after, str):
                raise errors.invalid_params("destination.after must be a chat URI")
            if after == chat_uri:
                raise errors.invalid_params("a chat cannot be placed after itself")
            if after not in target.chat_uris:
                raise errors.AhpError(-32008, f"{after} is not a chat of {target_uri}")

        if target is source:
            await self._reorder_chat(source, chat_uri, after)
        else:
            await self._transfer_chats(source, target, chat_uri, after)
        self._audit("chat.moved", connection, channel=chat_uri)
        return {"session": target.uri}

    async def _reorder_chat(self, session: _Session, chat: str, after: str | None) -> None:
        """Only the requested entry moves; `defaultChat` pins nothing."""
        order = self._catalogue_order(session)
        await self._publish_order(session, _placed(order, [chat], after))
        await self._mirror_summary(session)

    async def _publish_order(self, session: _Session, order: list[str]) -> None:
        """`session/chatsReordered` with the complete order, if it changed."""
        if order != self._catalogue_order(session):
            await self.sequencer.publish(
                session.uri, {"type": "session/chatsReordered", "chats": order}
            )

    async def _consent_to_move(
        self, source: _Session, moving: Sequence[str], destination_uri: str
    ) -> None:
        """Everything that can refuse a cross-session move, before any of it happens."""
        if any(chat in source.chat_providers for chat in moving):
            # "Hosts MAY refuse, as an unsupported destination, a move they cannot
            # support": a chat on another agent is served by this session's guest,
            # and its conversation lives there. Moving it would mean handing a live
            # agent session between sessions, so it is refused -- the chat or any
            # chat under it. Same code as a move to a session of another agent.
            raise errors.AhpError(
                -32009,
                "a chat on another agent than its session's cannot move to another session",
            )
        for chat in moving:
            if source.running(chat):
                # A transient source condition the spec lets a host refuse:
                # the turn's runner, sink and parked requests are this
                # session's, and would be stranded halfway across.
                raise errors.AhpError(
                    AHP_ERROR_CODES["Conflict"], f"{chat} has a turn running; move it afterwards"
                )
        provider = self._provider_of(source)
        if not isinstance(provider, TransfersChats):
            raise errors.AhpError(
                -32009, f"the {source.provider_id} agent cannot move chats between sessions"
            )
        try:
            agreed = await provider.chats_transferred(list(moving), source.uri, destination_uri)
        except Exception:
            _log.exception("chats_transferred failed")
            agreed = False
        if not agreed:
            raise errors.AhpError(-32009, f"the {source.provider_id} agent refused the move")

    async def _transfer_chats(
        self, source: _Session, target: _Session, chat: str, after: str | None
    ) -> None:
        if target.provider_id != source.provider_id:
            raise errors.AhpError(-32009, "a chat cannot move to a session of another agent")
        moving = [chat, *self._descendants(source, chat)]
        await self._consent_to_move(source, moving, target.uri)
        # Committed, then announced: every catalogue entry is captured while
        # the chat still belongs to the source, the ownership moves, and only
        # then do the synchronization actions go out.
        entries = {c: self._chat_entry(source, c) for c in moving}
        handed = self._hand_over(source, target, moving)
        for c in moving:
            await self.sequencer.publish(source.uri, {"type": "session/chatRemoved", "chat": c})
        for c in moving:
            entry, projected = entries[c]
            target.published_chats[c] = projected
            await self.sequencer.publish(
                target.uri, {"type": "session/chatAdded", "summary": entry}
            )
        await self._publish_order(target, _placed(self._catalogue_order(target), moving, after))
        await self._announce_moved(source, target, moving)
        await self._reclaim_terminals(target, list(handed.terminals))
        await self._seed_arrived_chats(target, moving)
        await self._rehost_chats(source, target, moving)
        await self._mirror_summary(source)
        await self._mirror_summary(target)
        await self._persist(source)
        await self._persist(target)
        await self._follow_moved_chats(moving, target.uri)

    def _agent_of(self, session: _Session, chat: str) -> str:
        """The provider id of the agent behind *chat*: its own if foreign, else its session's."""
        return session.chat_providers.get(chat, session.provider_id)

    def _agent_for(self, session: _Session, chat: str) -> AgentSession | None:
        """The agent session that serves *chat*: the guest of a foreign chat, else the session's.

        ``None`` when that agent is not running -- a restored session before its
        first use, or a guest whose provider is gone. Every per-chat call goes
        through here (turns, cancel, steering, truncation, config, folders,
        open/close); what is session-wide goes to `session.agent_session` and the
        guests explicitly.
        """
        provider = session.chat_providers.get(chat)
        if provider is None:
            return session.agent_session
        return session.guests.get(provider)

    def _provider_of_chat(self, session: _Session, chat: str) -> AgentProvider:
        """The provider whose agent serves *chat*: capability checks read this one."""
        return self.providers.get(self._agent_of(session, chat), self._provider_of(session))

    async def _announce_moved(
        self, source: _Session, target: _Session, chats: Sequence[str]
    ) -> None:
        """`chat/moved` on each moved chat's channel, after the catalogue actions (1.1.0).

        "After a cross-session move the host dispatches `chat/moved` on the chat's
        channel with its new session, `provider` and `config.schema`", published
        after `session/chatRemoved` and `session/chatAdded`. The reducer sets
        `provider` and `config.schema` from the action and CLEARS each one it
        leaves out, so they are computed here as it should leave them: `provider`
        only when the chat's agent differs from the destination session's (a moved
        chat keeps its agent), and the chat's own `config.schema` whenever it has
        one (dropping it would silently turn a chat with its own schema into one
        governed by the session's). `config.values` are untouched by the reducer.
        """
        for chat in chats:
            action: dict[str, Any] = {"type": "chat/moved", "session": target.uri}
            agent = self._agent_of(source, chat)
            if agent != target.provider_id:
                action["provider"] = agent
            state = self.sequencer.state_of(chat)
            config = state.get("config") if isinstance(state, Mapping) else None
            schema = config.get("schema") if isinstance(config, Mapping) else None
            if schema is not None:
                action["schema"] = copy.deepcopy(schema)
            await self.sequencer.publish(chat, action)

    async def _seed_arrived_chats(self, target: _Session, chats: Sequence[str]) -> None:
        """Give a moved chat a config if its new session has one and it had none.

        "A moved chat's `config.values` move unchanged", so a chat that has a
        config keeps it. One that has none (its old session had no config) gets
        the seed a chat created here would, as `chat/configChanged` -- the only
        action that can add a config to a chat.
        """
        session_state = self.sequencer.state_of(target.uri)
        for chat in chats:
            if _has_chat_config(self.sequencer.state_of(chat)):
                continue
            seeded = seed_chat_config(session_state)
            if seeded is not None:
                await self.sequencer.publish(
                    chat,
                    {"type": "chat/configChanged", "config": seeded["values"], "replace": True},
                )

    async def _rehost_chats(self, source: _Session, target: _Session, chats: Sequence[str]) -> None:
        """Tell both agents about chats a committed move took between them.

        After the commit, so these cannot refuse it -- `TransfersChats` was
        the provider's chance, before anything changed. The source's agent
        stops hosting them; the target's starts. A target whose agent is not
        running yet hears about them when it comes up, like any other chat.
        """
        for chat in chats:
            await self._close_chat(source, chat)
        for chat in chats:
            if self._agent_for(target, chat) is None:
                # Not running yet: it hears about the chat when it comes up. (Only
                # native chats move -- `_consent_to_move` refuses a foreign one.)
                continue
            state = self.sequencer.state_of(chat)
            if not isinstance(state, Mapping):
                continue
            if chat != target.chat_uri:
                await self._open_chat(
                    target, self._chat_context(target, chat, state, moved_from=source.uri)
                )
            await self._tell_chat_config(target, chat)

    async def _move_to_new_session(
        self, connection: Connection, source: _Session, chat: str
    ) -> _Session:
        """`newSession`: a session allocated for the chat, which becomes its default."""
        moving = [chat, *self._descendants(source, chat)]
        uri = f"{source.provider_id}:/{uuid.uuid4()}"
        await self._consent_to_move(source, moving, uri)
        source_state = self.sequencer.state_of(source.uri)
        params: dict[str, Any] = {"channel": uri, "provider": source.provider_id}
        if isinstance(source_state, Mapping):
            # The moved chat's own working-directory subset "MUST already be in
            # the session's", so the new session starts with the source's set.
            if isinstance(source_state.get("workingDirectories"), list):
                params["workingDirectories"] = list(source_state["workingDirectories"])
            config = source_state.get("config")
            if isinstance(config, Mapping) and isinstance(config.get("values"), Mapping):
                params["config"] = dict(config["values"])
        chat_state = self.sequencer.state_of(chat)
        title = chat_state.get("title") if isinstance(chat_state, Mapping) else None
        # Removed from the source first, then adopted -- not the other way
        # round: `_new_session` makes it the new session's default chat, and a
        # chat in two catalogues at once would answer to both.
        source.published_chats.pop(chat, None)
        handed = self._hand_over(source, None, [chat])
        await self.sequencer.publish(source.uri, {"type": "session/chatRemoved", "chat": chat})
        bring_up = await self._new_session(
            connection, params, title=title if isinstance(title, str) else None, adopt_chat=chat
        )
        created = self._sessions[uri]
        self._adopt(created, handed)
        await bring_up
        descendants = moving[1:]
        if descendants:
            entries = {c: self._chat_entry(source, c) for c in descendants}
            under = self._hand_over(source, created, descendants)
            for c in descendants:
                await self.sequencer.publish(source.uri, {"type": "session/chatRemoved", "chat": c})
            for c in descendants:
                entry, projected = entries[c]
                created.published_chats[c] = projected
                await self.sequencer.publish(
                    created.uri, {"type": "session/chatAdded", "summary": entry}
                )
            await self._reclaim_terminals(created, list(under.terminals))
        await self._announce_moved(source, created, moving)
        await self._reclaim_terminals(created, list(handed.terminals))
        # The moved chat is the new session's DEFAULT, which its agent already
        # knows as `AgentSessionContext.chat_uri`; its descendants are
        # announced as arriving.
        await self._seed_arrived_chats(created, moving)
        await self._rehost_chats(source, created, moving)
        await self._mirror_summary(source)
        await self._mirror_summary(created)
        await self._persist(source)
        await self._persist(created)
        return created

    def _hand_over(
        self, source: _Session, target: _Session | None, chats: Sequence[str]
    ) -> _HandedOver:
        """Move everything the host keeps per chat from *source* to *target*.

        With no *target* yet (a `newSession` move, before the session exists),
        the pieces are returned for :meth:`_adopt` to place.

        A worker chat's `origin_turn` is dropped, not carried: the turn belongs
        to the source session's run, so the moved chat fails closed (`None`).
        """
        handed = _HandedOver()
        for chat in chats:
            source.origin_turns.pop(chat, None)
            source.chat_uris.discard(chat)
            source.published_chats.pop(chat, None)
            handed.chats.append(chat)
            if chat in source.provider_chats:
                source.provider_chats.discard(chat)
                handed.provider_chats.add(chat)
            if chat in source.chat_changes:
                handed.chat_changes[chat] = source.chat_changes.pop(chat)
            for uri, owner in list(source.changeset_chats.items()):
                if owner == chat:
                    handed.changesets[uri] = (source.changesets.pop(uri), owner)
                    del source.changeset_chats[uri]
                    if uri in source.reviewed:
                        handed.reviewed[uri] = source.reviewed.pop(uri)
            for uri, owner in list(source.terminals.items()):
                if owner == chat:
                    handed.terminals[uri] = owner
                    del source.terminals[uri]
            for key, channel in list(source.canvases.items()):
                if key[0] == chat:
                    handed.canvases[key] = channel
                    del source.canvases[key]
        handed.content = source.content
        if target is not None:
            self._adopt(target, handed)
        return handed

    def _adopt(self, target: _Session, handed: _HandedOver) -> None:
        target.chat_uris.update(handed.chats)
        target.chat_changes.update(handed.chat_changes)
        for uri, (changeset, owner) in handed.changesets.items():
            target.changesets[uri] = changeset
            target.changeset_chats[uri] = owner
        target.reviewed.update(handed.reviewed)
        target.terminals.update(handed.terminals)
        target.canvases.update(handed.canvases)
        target.provider_chats.update(handed.provider_chats)
        if handed.content is not None:
            # A moved changeset's diffs, and the edit previews and `fileEdit`
            # results in a moved chat's transcript, are bytes in the SOURCE's
            # store; left there they would stop resolving the moment the chat
            # arrived. Only what the moving channels reference is copied, not
            # everything the source session ever stored.
            referenced: set[str] = set()
            for channel in [*handed.chats, *handed.changesets]:
                referenced |= content_uris(self.sequencer.state_of(channel))
            target.content.absorb(handed.content, referenced)

    async def _reclaim_terminals(self, target: _Session, terminals: Sequence[str]) -> None:
        """A moved chat's terminals now belong to its new session; say so."""
        for channel in terminals:
            state = self.sequencer.state_of(channel)
            claim = claim_from_wire(state.get("claim") if isinstance(state, Mapping) else None)
            if isinstance(claim, TerminalSessionClaim) and claim.session != target.uri:
                moved = TerminalSessionClaim(
                    target.uri, claim.chat, claim.turn_id, claim.tool_call_id
                )
                await self.sequencer.publish(
                    channel, {"type": "terminal/claimed", "claim": moved.to_wire()}
                )

    # ─── changesets ──────────────────────────────────────────────────────

    # ─── telling the policy which channels exist ─────────────────────────

    def _channel_created(
        self, connection: Connection | None, channel: str, *, session: str | None = None
    ) -> None:
        """Tell a `TracksChannels` policy about a channel, if it wants to know.

        Called at EVERY registration site rather than only at `createSession`,
        because a session goes on to create chats, terminals, changesets and
        watches, and a policy that only learned the session URI would refuse
        all of them. The prefix walk cannot substitute: a chat URI is
        `ahp-chat://<chatId>/<base64 session uri>`, so the session URI is
        inside it, not its parent.
        """
        if isinstance(self.policy, TracksChannels):
            info = connection.info if connection is not None else None
            self.policy.channel_created(info, channel, session=session)

    def _channel_dropped(self, channel: str) -> None:
        if isinstance(self.policy, TracksChannels):
            self.policy.channel_dropped(channel)

    def _session_metadata(self, session: str) -> Mapping[str, Any] | None:
        if isinstance(self.policy, TracksChannels):
            return self.policy.session_metadata(session)
        return None

    def _persisted_metadata(self, session: _Session) -> Mapping[str, Any] | None:
        """The policy's metadata, plus the session's principal when it has one."""
        metadata = self._session_metadata(session.uri)
        if session.principal is None:
            return metadata
        return {**(metadata or {}), PRINCIPAL_METADATA_KEY: session.principal}

    def _may_manage_automation(self, connection: Connection, uri: str, owner: str | None) -> bool:
        """Whether *connection* may see or act on the automation (or run) *uri*.

        The policy's optional `may_manage_automation` decides when it has one.
        Otherwise: allowed when the automation has no owner, an owner match
        when the connection has a principal, and -- for a connection with none
        -- allowed only when the policy has no `principal_of` at all. A raise
        from the hook refuses.
        """
        hook = getattr(self.policy, "may_manage_automation", None)
        if callable(hook):
            try:
                return bool(hook(connection.info, uri, owner))
            except Exception:
                _log.warning("policy.may_manage_automation failed; refusing", exc_info=True)
                return False
        if owner is None:
            return True
        principal = self._principal_of(connection)
        if principal is None:
            # Anonymous. Under a policy with no `principal_of` that is everyone,
            # and everything is everyone's. Under one WITH it, it is a peer the
            # policy could not name (or whose lookup raised): not the owner.
            return not self._names_principals()
        return owner == principal

    def _names_principals(self) -> bool:
        """Whether the policy tells people apart (has `principal_of`)."""
        return callable(getattr(self.policy, "principal_of", None))

    def _may_modify(self, connection: Connection, channel: str) -> bool:
        """May *connection* edit *channel*'s session or chats (owner or `drive`)?

        A policy with no notion of levels has one answer for reading and
        writing, so `may_see_channel` stands in.
        """
        hook = getattr(self.policy, "may_modify_channel", None)
        if callable(hook):
            return bool(hook(connection.info, channel))
        return self.policy.may_see_channel(connection.info, channel)

    def _may_manage(self, connection: Connection, channel: str) -> bool:
        """May *connection* dispose *channel*'s session (owner only)?"""
        hook = getattr(self.policy, "may_manage_channel", None)
        if callable(hook):
            return bool(hook(connection.info, channel))
        return self.policy.may_see_channel(connection.info, channel)

    @property
    def _sharing(self) -> SharingPolicy | None:
        """The policy, when it supports sharing sessions (`ahp-py/shareSession`)."""
        policy = self.policy
        return policy if isinstance(policy, SharingPolicy) else None

    def _owned_session(self, connection: Connection, channel: str) -> _Session:
        """The session *channel* when *connection* owns it.

        A missing session and one the caller may not manage raise the same
        `session_not_found`, so the answer never reveals that a session exists.
        """
        session = self._sessions.get(channel)
        if session is None or not self._may_manage(connection, channel):
            raise errors.session_not_found(channel)
        return session

    def _share_session(self, connection: Connection, params: Mapping[str, Any]) -> dict[str, Any]:
        sharing = self._sharing
        assert sharing is not None
        parsed = parse_share_session(params)
        self._owned_session(connection, parsed.channel)
        grantee = Grantee(parsed.kind, parsed.grantee_id)
        try:
            if parsed.level is None:
                sharing.revoke(parsed.channel, grantee)
            else:
                sharing.grant(parsed.channel, grantee, parsed.level)
        except KeyError:
            raise errors.session_not_found(parsed.channel) from None
        return {}

    def _session_grants(self, connection: Connection, params: Mapping[str, Any]) -> dict[str, Any]:
        sharing = self._sharing
        assert sharing is not None
        channel = parse_session_grants(params)
        self._owned_session(connection, channel)
        try:
            grants = sharing.grants_of(channel)
        except KeyError:
            raise errors.session_not_found(channel) from None
        return {"grants": [grant_to_wire(g.kind, g.id, level) for g, level in grants.items()]}

    def _on_grants_changed(self, session_uri: str) -> None:
        """A policy changed who a session is shared with.

        Re-persists the session, and unsubscribes every connection that may no
        longer observe a channel it holds. Revocation also applies to the next
        request through the policy; this is what ends the stream already open.
        Without a running loop (a grant made before the host serves) there is
        nothing subscribed and the next save carries the grants.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._spawn(self._apply_grants(session_uri))

    async def _apply_grants(self, session_uri: str) -> None:
        session = self._sessions.get(session_uri)
        if session is not None:
            try:
                await self._persist(session, immediate=True)
            except Exception:
                _log.warning("persisting grants for %s failed", session_uri, exc_info=True)
        await self.sequencer.prune_subscribers(
            lambda subscriber, channel: (
                not isinstance(subscriber, Connection) or self._may_observe(subscriber, channel)
            )
        )
        if session is not None:
            await self._retire_unobserving_active_clients(session)

    async def _retire_unobserving_active_clients(self, session: _Session) -> None:
        """Remove active clients whose connection can no longer see the session.

        Same as a disconnect: a revoked grantee's client tools must stop being
        offered, and its parked calls are failed.
        """
        for connection in list(self._connections):
            client_id = connection.client_id
            # Matched by the recorded publisher, not by `clientId` alone: that is
            # client-asserted, so a second connection can claim another's id.
            if (
                client_id not in session.active_publishers
                or session.active_publishers[client_id] != self._principal_of(connection)
                or self._may_observe(connection, session.uri)
            ):
                continue
            state = self.sequencer.state_of(session.uri)
            clients = state.get("activeClients") if isinstance(state, Mapping) else None
            if not any(
                isinstance(c, Mapping) and c.get("clientId") == client_id for c in clients or ()
            ):
                continue
            session.active_publishers.pop(client_id, None)
            await self.sequencer.publish(
                session.uri, {"type": "session/activeClientRemoved", "clientId": client_id}
            )
            await self._tell_active_clients(session)
            await self._fail_client_tools(session, client_id, "access to the session was revoked")

    def _may_observe(self, connection: Connection, channel: str) -> bool:
        """`Policy.may_see_channel`, and for a run channel also its automation's owner.

        The second half holds under any policy with a principal, not only one
        that tracks channels: a run's URI is unguessable but not secret.
        """
        if not self.policy.may_see_channel(connection.info, channel):
            return False
        if self._searches.knows(channel):
            # A search belongs to the client that created it, whoever else the
            # policy would let see the URI.
            return self._searches.may_observe(self._search_owner(connection), channel)
        if self.sequencer.reducer_of(channel) == "automationRun":
            record = self._record_of_run(channel)
            if record is not None:
                return self._may_manage_automation(connection, channel, record.principal)
        return True

    def _record_of_run(self, run_uri: str) -> AutomationRecord | None:
        return self._run_records.get(run_uri)

    def _plugin_copy_owner(self, uri: str) -> AutomationRecord | None:
        parts = split_copy_uri(uri)
        if parts is None:
            return None
        return self._copy_records.get((parts[0], parts[1]))

    @staticmethod
    def _copy_key(resource: str, plugin_id: str) -> tuple[str, str]:
        return copy_root(resource, plugin_id).split("/")[1], plugin_id

    def _index_copies(self, record: AutomationRecord, *, keep: bool = True) -> None:
        """Make `_copy_records` name *record* for exactly the copies it holds."""
        for key in [k for k, r in self._copy_records.items() if r is record]:
            del self._copy_records[key]
        if keep:
            for plugin_id in record.captures:
                self._copy_records[self._copy_key(record.resource, plugin_id)] = record

    def _claim_for(self, principal: str | None, *channels: str) -> None:
        """Tell a policy that tracks owners (`claim`) who owns these channels.

        For what the host creates on its own, where no connection exists to ask
        `channel_created` about: an automation, its runs, and a run's session.
        """
        claim = getattr(self.policy, "claim", None)
        if principal is not None and callable(claim):
            claim(principal, *channels)

    def _principal_of(self, connection: Connection | None) -> str | None:
        """Who *connection* is, by the policy's optional `principal_of` hook.

        ``None`` for no connection, no hook, a failing hook, or an empty answer:
        an anonymous turn, never a refused one. A clientId is not an identity
        and is never consulted.
        """
        hook = getattr(self.policy, "principal_of", None)
        if connection is None or not callable(hook):
            return None
        try:
            principal = hook(connection.info)
        except Exception:
            _log.warning("policy.principal_of failed; treating as anonymous", exc_info=True)
            return None
        return principal if isinstance(principal, str) and principal else None

    def _serve_plugin_copy(
        self,
        connection: Connection,
        method: str,
        uri: str,
        params: Mapping[str, Any],
        byte_range: tuple[int, int | None] | None = None,
    ) -> dict[str, Any]:
        """`resource*` on a captured automation plugin: "clients can browse
        [it] with `resourceRead`". Visible to whoever can see the catalogue."""
        if not self.policy.may_see_channel(connection.info, AUTOMATIONS_URI):
            raise errors.AhpError(-32009, f"Not permitted to read {uri}")
        found = self._plugin_copy_at(uri)
        if found is None:
            raise errors.AhpError(-32008, f"No such content: {uri}")
        owner = self._plugin_copy_owner(uri)
        if owner is not None and not self._may_manage_automation(
            connection, owner.resource, owner.principal
        ):
            raise errors.AhpError(-32009, f"Not permitted to read {uri}")
        copy_, path = found
        data = copy_.files.get(path)
        if data is not None:
            if method == "resourceList":
                raise errors.invalid_params(f"{uri} is not a directory")
            if method == "resourceResolve":
                return ResourceInfo(uri=uri, type="file", size=len(data)).to_wire()
            if byte_range is not None:
                return _ranged_from_whole(
                    ResourceContent(data=data), params.get("encoding"), byte_range
                )
            return _read_result(ResourceContent(data=data), params.get("encoding"))
        listed = copy_.entries(path)
        if listed is None:
            raise errors.AhpError(-32008, f"No such content: {uri}")
        if method == "resourceList":
            return {"entries": listed}
        if method == "resourceResolve":
            return ResourceInfo(uri=uri, type="directory").to_wire()
        raise errors.invalid_params(f"{uri} is a directory")

    # ─── redaction after publishing ──────────────────────────────────────

    async def redact(
        self,
        channel: str,
        turn_id: str,
        part_id: str,
        reason: str,
        *,
        actor: str,
        keep_meta: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Replace one response part's content with a redaction marker, everywhere.

        Host-initiated by design: there is no client-dispatchable path. A client
        dispatching ``ahp-py/chat/partRedacted`` is refused by the unconditional
        client-dispatch gate (invariant 11) and echoed with ``rejectionReason``
        (invariant 12). No ``Policy`` hook is consulted because the embedder is
        the caller.

        The agent's own context -- the provider's conversation state -- is NOT
        redacted; only the shared view is. A session title the host seeded from
        a first message is not changed either.

        Connections that advertised the extension get the action live; the rest
        are owed a snapshot and never see an unknown action. Replay across the
        redaction is cut (``docs/decisions/0007``). The store is written before
        this returns, and the audit entry names who, when, what and why -- never
        the content. *actor* is required: the audit's "who" is never null.

        Raises :class:`RedactionError` for a target that is not there (also when
        it vanishes between the check and the sequencer's lock: nothing is
        sequenced, delivered or audited then), for a missing actor, and during
        shutdown (``aclose``: refused before anything is published, because the
        store is no longer written). If the redaction is published but the
        store write fails, the audit entry is still recorded with
        ``persisted: false`` and the error, and :class:`RedactionError` says
        the stored session may still hold the original. Returns the envelope.
        """
        if self.sequencer.reducer_of(channel) != "chat":
            raise RedactionError(f"{channel} is not a chat channel")
        part = find_part(self.sequencer.state_of(channel), turn_id, part_id)
        if part is None:
            raise RedactionError(f"no part {part_id!r} in turn {turn_id!r} of {channel}")
        kind = part.get("kind")
        if kind not in REDACTABLE_PART_KINDS:
            raise RedactionError(f"a {kind!r} part cannot be redacted")
        redacted_at = iso(now or datetime.now(UTC))
        action = part_redacted(turn_id, part_id, reason, redacted_at, meta=keep_meta)
        return await self._publish_redaction(
            channel,
            action,
            original=part,
            target={"turnId": turn_id, "partId": part_id},
            reason=reason,
            actor=actor,
            redacted_at=redacted_at,
        )

    async def redact_message(
        self,
        channel: str,
        turn_id: str,
        reason: str,
        *,
        actor: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Redact a turn's user message. Same rules as :meth:`redact` (ADR 0007).

        Host-initiated only; the agent's own context is not redacted; a session
        title seeded from this message is not changed.
        """
        if self.sequencer.reducer_of(channel) != "chat":
            raise RedactionError(f"{channel} is not a chat channel")
        turn = find_turn(self.sequencer.state_of(channel), turn_id)
        if turn is None:
            raise RedactionError(f"no turn {turn_id!r} in {channel}")
        message = turn.get("message")
        if not isinstance(message, Mapping):
            raise RedactionError(f"turn {turn_id!r} of {channel} has no message to redact")
        redacted_at = iso(now or datetime.now(UTC))
        return await self._publish_redaction(
            channel,
            message_redacted(turn_id, reason, redacted_at),
            original=message,
            target={"turnId": turn_id, "target": "message"},
            reason=reason,
            actor=actor,
            redacted_at=redacted_at,
        )

    async def _publish_redaction(
        self,
        channel: str,
        action: Mapping[str, Any],
        *,
        original: Any,
        target: Mapping[str, Any],
        reason: str,
        actor: str,
        redacted_at: str,
    ) -> dict[str, Any]:
        # Refused BEFORE anything is published. Once `aclose` has written every
        # session, `_persist` is a deliberate no-op (the process stopping must
        # not overwrite what the next one needs), so a redaction published now
        # would reach the live view but never the store: the caller would hear
        # "done" with the secret still on disk. An explicit error is the honest
        # answer; the operator redacts again after the restart.
        if self._closing:
            raise RedactionError("the host is shutting down; nothing was redacted")
        if not isinstance(actor, str) or not actor.strip():
            raise RedactionError("a redaction needs a stated actor (who is doing this)")
        envelope = await self.sequencer.redact(
            channel, action, lambda s: apply_redaction(s, action), deliver=redacts_live
        )
        if envelope is None:
            raise RedactionError(f"{channel} is gone")
        # From here the redaction IS published, so the audit entry is written
        # whatever happens to the store: an operator reading the log must be able
        # to see that a redaction happened and whether it reached disk.
        persisted = True
        failure: str | None = None
        session = self._session_for(channel)
        if session is not None:
            try:
                # Stored content the original referenced goes with it, then the
                # rewritten state is on disk before the caller hears "done".
                for uri in content_uris(original):
                    session.content.discard(uri)
                if self._closing:
                    # Shutdown began while the redaction was being sequenced;
                    # `_persist` would silently skip the write.
                    raise RuntimeError("the host began shutting down before the store was written")
                await self._persist(session, immediate=True)
            except Exception as exc:
                persisted = False
                failure = f"{type(exc).__name__}: {exc}"
                _log.exception("redaction on %s was published but not stored", channel)
        # Identifiers, who, when, why -- never the part or the message.
        self._audit(
            AUDIT_KIND,
            None,
            channel=channel,
            reason=reason,
            detail={
                **target,
                "redactedAt": redacted_at,
                "actor": actor,
                "serverSeq": envelope["serverSeq"],
                "persisted": persisted,
                "error": failure,
            },
        )
        if not persisted:
            raise RedactionError(
                f"redaction of {channel} was published (serverSeq {envelope['serverSeq']}) but "
                f"could not be stored ({failure}); the stored session may still hold the "
                "original, so redact again once the store works"
            )
        return envelope

    def _content_owner(self, uri: str) -> _Session | None:
        """The session whose store holds `uri`, if any."""
        for session in self._sessions.values():
            if session.content.owns(uri):
                return session
        return None

    async def publish_changeset(
        self,
        session_uri: str,
        changeset: Changeset,
        changes: Sequence[FileChange],
        *,
        chat: str | None = None,
    ) -> str:
        """Publish (or refresh) a changeset and its file list.

        The channel is registered here, when the host mints the URI, so a
        subscribe is answered by an exact-string lookup and nothing ever parses
        a channel URI (invariant 15).

        *chat* scopes it to one of the session's chats (1.0.0): it is then
        advertised in that chat's `ChatState.changesets` rather than the
        session's, and its roll-up is the chat's `ChatSummary.changes`. Scope
        it to the chat's effective working directories -- its own subset when
        it has one, else the session's. A refresh keeps the scope the first
        publish chose, so a caller that only knows the changeset (an operation
        handler republishing it) cannot move it; naming a different chat is an
        error.
        """
        session = self._sessions.get(session_uri)
        if session is None:
            raise errors.session_not_found(session_uri)

        previous = session.changesets.get(changeset.uri)
        first = previous is None
        scope = session.changeset_chats.get(changeset.uri) if not first else chat
        if chat is not None and chat != scope:
            raise ValueError(f"{changeset.uri} is not scoped to {chat}")
        if scope is not None and scope not in session.chat_uris:
            raise errors.AhpError(-32008, f"No such chat: {scope}")
        if not first:
            # `recomputing` before the list is replaced (1.0.0). Without a
            # status change the file list swaps under the user with nothing to
            # say a refresh happened. Not `computing`: that now means "no
            # completed result yet", and a client renders it as an empty
            # placeholder -- while here `files` still holds the previous
            # result, which the spec says stays visible until the replacement
            # lands. The first publish registers the channel in `computing`.
            await self.sequencer.publish(
                changeset.uri, {"type": "changeset/statusChanged", "status": "recomputing"}
            )

        already = self._reviewed_ids(session, changeset.uri)
        files = [
            file_entry(change, session.content, reviewed=_entry_id(change) in already)
            for change in changes
        ]
        session.changesets[changeset.uri] = changeset
        if scope is not None:
            session.changeset_chats[changeset.uri] = scope
        if first:
            await self.sequencer.register_channel(
                changeset.uri, {"status": "computing", "files": []}, "changeset"
            )
            # No connection here -- a changeset is published by the PROVIDER,
            # out of band. Ownership is inherited from the session it belongs
            # to, which is why `session` is part of the signature.
            self._channel_created(None, changeset.uri, session=session_uri)
        # Re-emitted whenever the ENTRY changed, not only on the first publish.
        # The catalogue is the only copy a client has of the label, the
        # description and `capabilities.review`, and it was written once and
        # never again -- so a changeset that became reviewable stayed
        # un-reviewable on screen while `_validate_review` read the new entry
        # and accepted the review anyway. Full-replacement semantics, so the
        # whole catalogue goes out.
        if previous is None or previous.to_catalogue_entry() != changeset.to_catalogue_entry():
            await self._publish_changeset_catalogue(session, scope)

        # `contentChanged` replaces the file list wholesale and carries the
        # operations in the same action, so a client never sees a changeset with
        # files but no buttons.
        #
        # ALWAYS carried, empty list included: on this action "omit when
        # operations are unchanged", so omitting an empty list left the previous
        # buttons standing. That is not cosmetic -- `_declared_operation`
        # answers "did this changeset declare it" out of the channel's state, so
        # a republish that withdrew every operation left them all invocable.
        action: dict[str, Any] = {
            "type": "changeset/contentChanged",
            "files": files,
            "operations": self._operations_wire(session, changeset),
        }
        await self.sequencer.publish(changeset.uri, action)
        await self.sequencer.publish(
            changeset.uri, {"type": "changeset/statusChanged", "status": "ready"}
        )

        # The roll-up a session list renders, summed from the per-file diffs the
        # host just computed -- so the list and the changeset cannot disagree.
        if scope is not None:
            session.chat_changes[scope] = changes_summary(files)
        await self._set_changes_summary(session, files)
        return changeset.uri

    async def _drop_changesets(self, session: _Session, uris: Sequence[str]) -> None:
        for changeset_uri in uris:
            await self.sequencer.publish(changeset_uri, {"type": "changeset/cleared"})
            await self.sequencer.drop_channel(changeset_uri)
            self._channel_dropped(changeset_uri)
            session.changesets.pop(changeset_uri, None)
            session.changeset_chats.pop(changeset_uri, None)
            session.reviewed.pop(changeset_uri, None)

    async def _publish_changeset_catalogue(self, session: _Session, chat: str | None) -> None:
        """Republish one catalogue -- the session's, or *chat*'s -- whole.

        Full-replacement semantics on both actions, so every entry in that
        scope goes out, and only those: a chat's changesets are not in the
        session's catalogue, and the other way round.
        """
        entries = [
            c.to_catalogue_entry()
            for uri, c in session.changesets.items()
            if session.changeset_chats.get(uri) == chat
        ]
        if chat is None:
            action = {"type": "session/changesetsChanged", "changesets": entries}
            await self.sequencer.publish(session.uri, action)
        else:
            action = {"type": "chat/changesetsChanged", "changesets": entries}
            await self.sequencer.publish(chat, action)

    async def _set_changes_summary(
        self, session: _Session, files: Sequence[Mapping[str, Any]]
    ) -> None:
        # `SessionSummary.changes` has no action of its own, so it cannot ride
        # on the session channel: it was written straight into `SessionState`,
        # which declares no such key, and with no envelope behind it every
        # already-subscribed client kept the old number while every later one
        # got a field the schema does not define. It belongs to the summary
        # alone, and `root/sessionSummaryChanged` is the frame that carries it.
        session.changes = changes_summary(files)
        await self._mirror_summary(session)

    def _reviewed_ids(self, session: _Session, channel: str) -> set[str]:
        """Which files are ticked, reconciled from the channel's own state.

        `changeset/contentChanged` replaces the file list wholesale, so a
        republish that did not restate the ticks cleared every one -- which
        reads from the outside as the checkbox being broken, and is how it was
        reported.

        Reconciled from state rather than recorded at dispatch, because the
        action has TWO originators. "Unlike every other `changeset/*` action
        this one is client-dispatchable ... The server MAY also originate it
        (e.g. an agent marking its own output reviewed)." Only the client path
        ran through `_react`, so the host's own tick -- the `ahs-review`
        operation the demo ships -- was wiped by the very republish that
        operation triggers. The reducer has already applied both by the time
        anyone republishes, so the state is the one place that has seen each.

        Ids absent from the current list keep whatever was remembered: a file
        that leaves the changeset and comes back should not silently lose its
        tick, and the state cannot say anything about a file it does not hold.
        """
        remembered = session.reviewed.setdefault(channel, set())
        state = self.sequencer.state_of(channel)
        entries = state.get("files") if isinstance(state, Mapping) else None
        for entry in entries or ():
            if not isinstance(entry, Mapping):
                continue
            identifier = entry.get("id")
            if not isinstance(identifier, str):
                continue
            # `is True` rather than truthiness: "absent is equivalent to
            # `false`", and an explicit `false` must clear the memory, not be
            # confused with an absent key.
            if entry.get("reviewed") is True:
                remembered.add(identifier)
            else:
                remembered.discard(identifier)
        return remembered

    def _operation_target(
        self, declared: Mapping[str, Any], operation: str, target: Any
    ) -> Mapping[str, Any] | None:
        """Validate `invokeChangesetOperation.target` against declared scopes.

        "Required iff the chosen scope is `resource` or `range`", and "the
        `kind` MUST match one of the operation's declared `scopes`". Checked
        here rather than left to each handler: an embedder writing a per-file
        operation should be able to trust that a target is present when the
        scope says it will be.

        Takes the PUBLISHED entry, not an id to look up. The lookup used to
        live here and returned an empty set for an id the changeset never
        declared, which made every `if declared` guard below vacuous -- so an
        undeclared id skipped the scope and target checks entirely, on its way
        to a handler that should never have been reached.
        """
        kinds = {kind for kind in declared.get("scopes") or () if isinstance(kind, str)}
        if target is None:
            if kinds and "changeset" not in kinds:
                raise errors.invalid_params(f"{operation!r} requires a target")
            return None
        if not isinstance(target, Mapping):
            raise errors.invalid_params("target must be an object")
        kind = target.get("kind")
        if kind not in ("resource", "range"):
            raise errors.invalid_params(f"unknown target kind {kind!r}")
        if kind not in kinds:
            raise errors.invalid_params(f"{operation!r} does not declare the {kind!r} scope")
        if not isinstance(target.get("resource"), str):
            raise errors.invalid_params("target.resource is required")
        if kind == "range":
            # The range variant requires `range`, and `TextRange` requires both
            # ends. Without this the handler is the first thing to notice, and
            # what it raises becomes -32603 -- "the host has a bug" for an
            # unambiguous caller mistake.
            span = target.get("range")
            if not isinstance(span, Mapping) or not all(
                isinstance(span.get(end), Mapping) for end in ("start", "end")
            ):
                raise errors.invalid_params("a range target requires range.start and range.end")
        return target

    def _declared_operation(self, channel: str, operation: str) -> Mapping[str, Any] | None:
        """The operation as this changeset currently publishes it, or ``None``.

        "The server validates that `operationId` exists in the changeset's
        current `operations` list" -- current, so the published state is the
        authority rather than the embedder's registry. The two differ on
        purpose: the demo gates `commit` out of the list when nothing is
        staged while leaving the handler registered, and without this check
        the button that is not on screen still ran.
        """
        state = self.sequencer.state_of(channel)
        operations = state.get("operations") if isinstance(state, Mapping) else None
        for entry in operations or ():
            if isinstance(entry, Mapping) and entry.get("id") == operation:
                return entry
        return None

    async def _invoke_changeset_operation(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Run a registered operation: the embedder's, or one a provider declared.

        There are no built-in ones.

        `commit`, `create-pr`, `discard-changes` and `sync` are VS Code private
        string constants, not protocol names. One is a credentialed network call
        and one irreversibly destroys work, so what an operation id means is the
        embedder's decision and this host ships none of them.
        """
        channel = params.get("channel")
        operation = params.get("operationId")
        if not isinstance(channel, str) or not isinstance(operation, str):
            raise errors.invalid_params("channel and operationId are required")
        if self.sequencer.reducer_of(channel) != "changeset":
            raise errors.invalid_params(f"{channel} is not a changeset")
        if not self.policy.may_invoke_operation(connection.info, channel, operation):
            raise errors.AhpError(-32009, f"Not permitted to invoke {operation}")

        # Membership FIRST. "Undeclared" is a refusal, not a licence: an id the
        # changeset does not currently offer is one no client should have been
        # able to press, and treating it as unconstrained is worse than
        # treating it as unknown -- it was reaching the handler with no scope
        # or target validation at all.
        declared = self._declared_operation(channel, operation)
        if declared is None:
            raise errors.invalid_params(f"{channel} does not declare {operation!r}")

        handler = self._operations.get(operation)
        if handler is None:
            raise errors.invalid_params(f"unknown operation {operation!r}")

        target = self._operation_target(declared, operation, params.get("target"))

        # Refused while the agent is writing. Committing or reverting mid-turn
        # races the agent's own writes on the same files, and nothing on screen
        # says so. The reference host both greys the buttons and refuses the
        # invoke; greying alone is advisory, since the request can still arrive
        # from a stale UI.
        owner = next((s for s in self._sessions.values() if channel in s.changesets), None)
        # ANY chat: a commit races the agent's writes wherever they come from.
        if owner is not None and owner.running():
            raise errors.invalid_params(f"{operation!r} is disabled while a turn is active")

        context = OperationContext(
            params=operation_params(params.get("_meta")),
            principal=self._principal_of(connection),
        )
        await self.sequencer.publish(
            channel,
            {
                "type": "changeset/operationStatusChanged",
                "operationId": operation,
                "status": "running",
            },
        )
        try:
            if _takes_context(handler):
                outcome = await handler(channel, operation, target, context)  # type: ignore[call-arg]
            else:
                outcome = await handler(channel, operation, target)  # type: ignore[call-arg]
        except Exception as exc:
            await self.sequencer.publish(
                channel,
                {
                    "type": "changeset/operationStatusChanged",
                    "operationId": operation,
                    "status": "error",
                    "error": {"message": f"{type(exc).__name__}: {exc}"},
                },
            )
            # AND fail the request. The client's operation mapper drops `error`
            # entirely and computes enablement from `status !== "disabled" &&
            # status !== "running"`, so an `error` status renders exactly like
            # `idle` -- a failed operation was visually identical to one that
            # did nothing, which is precisely the complaint. A rejected request
            # is the one failure channel the client does surface.
            raise errors.AhpError(
                JSON_RPC_ERROR_CODES["InternalError"],
                f"{operation} failed: {type(exc).__name__}: {exc}",
            ) from exc
        await self.sequencer.publish(
            channel,
            {
                "type": "changeset/operationStatusChanged",
                "operationId": operation,
                "status": "idle",
            },
        )
        # Only `message` and `followUp` are `InvokeChangesetOperationResult` fields.
        if isinstance(outcome, Mapping):
            return {k: outcome[k] for k in ("message", "followUp") if k in outcome}
        return {}

    def _operations_wire(self, session: _Session, changeset: Changeset) -> list[dict[str, Any]]:
        """The operations, greyed out while the agent is writing.

        `status: "disabled"` is what the client reads for enablement. Without
        it a user can commit or revert mid-turn, racing the agent's own writes,
        with nothing on screen to suggest they should not.

        A snapshot of one instant, which is why `_sync_operation_status` exists:
        a provider can only publish a changeset from inside its own turn, so
        every publish sampled "busy" and, with nothing to re-evaluate it, every
        control stayed greyed for the life of the session.
        """
        busy = bool(session.running())
        wire: list[dict[str, Any]] = []
        for operation in changeset.operations:
            entry = operation.to_wire()
            if busy:
                entry["status"] = "disabled"
            wire.append(entry)
        return wire

    async def _sync_operation_status(self, session: _Session) -> None:
        """Re-grey, or un-grey, every operation this session publishes.

        Called at both ends of a turn. The gate is "is a turn in flight", which
        was sampled once at publish time -- and since a provider publishes from
        inside the turn that produced the changes, the answer was always yes and
        never revisited. Every button was disabled from the first publish until
        the session died.

        `busy` is recomputed here rather than passed in, so a turn that starts
        while this is queued still ends up with the right answer.

        Only `idle` and `disabled` are touched. `running` belongs to an
        invocation in flight and `error` to the last one that failed -- and the
        client renders `error` as the only trace a failed operation leaves, so
        overwriting either would erase feedback this gate knows nothing about.
        """
        target = "disabled" if session.running() else "idle"
        for changeset_uri in list(session.changesets):
            state = self.sequencer.state_of(changeset_uri)
            operations = state.get("operations") if isinstance(state, Mapping) else None
            for entry in operations or ():
                if not isinstance(entry, Mapping):
                    continue
                identifier = entry.get("id")
                if entry.get("status") not in ("idle", "disabled") or not isinstance(
                    identifier, str
                ):
                    continue
                if entry.get("status") == target:
                    continue
                await self.sequencer.publish(
                    changeset_uri,
                    {
                        "type": "changeset/operationStatusChanged",
                        "operationId": identifier,
                        "status": target,
                    },
                )

    def register_operation(self, operation_id: str, handler: OperationHandler) -> None:
        """Make an operation invocable. Explicit, per operation, by the embedder.

        An id a provider declared (`ProvidesOperations`) is refused; the
        embedder's own id registered again is overwritten.
        """
        declared_by = self._provider_operations.get(operation_id)
        if declared_by is not None:
            raise ValueError(
                f"operation {operation_id!r} is already registered by provider {declared_by!r}"
            )
        self._operations[operation_id] = handler

    def session_of_changeset(self, changeset_uri: str) -> str | None:
        """Which session owns this changeset, if any.

        An operation handler is given the CHANGESET uri, but republishing takes
        the SESSION uri -- and an operation that changes the tree has to
        republish, because the client discards the `invokeChangesetOperation`
        result entirely and the changeset is the only feedback it renders.
        Without this an embedder has to reach into private state to close that
        loop.
        """
        for uri, session in self._sessions.items():
            if changeset_uri in session.changesets:
                return uri
        return None

    # ─── resource watches ────────────────────────────────────────────────

    async def _create_resource_watch(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        if self.watcher is None:
            raise errors.AhpError(-32009, "This host does not watch resources")
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise errors.invalid_params("uri is required")

        # Resolved first, so the policy and the watch both name the canonical
        # target rather than whatever route the peer took to it.
        info = await self.resources.resolve(uri)
        # THE JAIL, and it was missing here. `RootedFilesystemResourceProvider`
        # lets a STRICT ANCESTOR of the served root resolve, so a directory
        # picker can stat the parent of a path before the path itself -- and
        # every other surface then refuses it. This one did not, so a recursive
        # watch rooted at an ancestor (up to `file:///`) was accepted and the
        # poller walked it, reporting names, existence and change timing for
        # files the same peer is refused a read of. The provider's own docstring
        # promises "reads, writes and watches stay refused"; two of three were
        # true. Found by driving the Python client against this host.
        if not self._inside_the_jail(info.uri):
            raise errors.AhpError(-32009, f"Not permitted to watch {uri}")
        if not self.policy.may_access_resource(connection.info, "list", info.uri):
            raise errors.AhpError(-32009, f"Not permitted to watch {uri}")

        owned = sum(1 for w in self._watches.values() if w.owner is connection)
        if owned >= self._max_watches:
            # A cap, because `createResourceWatch` is unauthenticated beyond the
            # connection and each watch is a standing background cost.
            raise errors.AhpError(-32009, "Too many watches on this connection")

        request = WatchRequest(
            root=info.uri,
            recursive=bool(params.get("recursive")),
            excludes=_items(params.get("excludes")),
            includes=_items(params.get("includes")),
        )
        channel = new_watch_channel()
        await self.sequencer.register_channel(channel, request.to_state(), "resourceWatch")
        self._channel_created(connection, channel)
        self._watches[channel] = _Watch(request=request, owner=connection)
        return {"channel": channel}

    def channel_observed(self, channel: str) -> None:
        """First subscriber: start watching.

        Started here rather than at `createResourceWatch` so a client that
        creates a watch and never subscribes costs nothing, and so a watcher
        cannot outlive the audience that justified it.
        """
        watch = self._watches.get(channel)
        if watch is None or self.watcher is None or watch.started:
            return
        watch.started = True
        self._spawn(self._start_watch(channel, watch))

    def channel_unobserved(self, channel: str) -> None:
        """Last subscriber gone: stop watching and drop the channel."""
        watch = self._watches.pop(channel, None)
        if watch is None:
            return
        self._spawn(self._stop_watch(channel, watch))

    async def _release_watches(self, connection: Connection) -> None:
        """Drop the watches this connection created and nobody ever subscribed to.

        `channel_unobserved` was the only release path and it cannot fire
        without a subscriber, so a peer that called `createResourceWatch` and
        never subscribed left the channel registered, the `_Watch` in this dict
        and a STRONG REFERENCE to its closed connection behind -- for the life
        of the host, once per call. `max_watches_per_connection` does not bound
        it, because a fresh connection gets a fresh allowance. The spec makes
        the teardown a MUST: "when every subscriber has unsubscribed (or the
        underlying connection drops), the receiver MUST release the watcher"
        (`CreateResourceWatchParams`).

        `started` is the "has ever been observed" flag, and it is exactly the
        test that is wanted: an entry still here with `started` set has a live
        subscriber (an unobserved one is popped by `channel_unobserved`), and
        severing that peer's watch because the CREATOR walked away would break
        a channel the spec keeps alive until its last subscriber goes.
        """
        for channel, watch in list(self._watches.items()):
            if watch.owner is connection and not watch.started:
                del self._watches[channel]
                await self._stop_watch(channel, watch)

    async def _start_watch(self, channel: str, watch: _Watch) -> None:
        assert self.watcher is not None
        with contextlib.suppress(Exception):
            await self.watcher.start(watch.request, lambda c: self._on_changes(channel, c))

    async def _stop_watch(self, channel: str, watch: _Watch) -> None:
        if self.watcher is not None and watch.started:
            with contextlib.suppress(Exception):
                await self.watcher.stop(watch.request)
        if watch.flush is not None:
            watch.flush.cancel()
        await self.sequencer.drop_channel(channel)

    def _on_changes(self, channel: str, changes: Sequence[ResourceChange]) -> None:
        """Buffer a batch, and schedule one action for the whole interval.

        A `git checkout` produces thousands of events. Published individually
        that is thousands of sequence numbers, reducer passes and fan-outs --
        and enough log entries to evict this channel's own replay history.
        """
        watch = self._watches.get(channel)
        if watch is None:
            return
        watch.buffered.extend(changes)
        if watch.flush is None or watch.flush.done():
            watch.flush = asyncio.create_task(self._flush_watch(channel))
            self._background.add(watch.flush)
            watch.flush.add_done_callback(self._background.discard)

    async def _flush_watch(self, channel: str) -> None:
        await asyncio.sleep(DEFAULT_COALESCE_SECONDS)
        watch = self._watches.get(channel)
        if watch is None or not watch.buffered:
            return
        batch, watch.buffered = watch.buffered, []
        await self.sequencer.publish(
            channel,
            {
                "type": "resourceWatch/changed",
                "changes": {"items": [c.to_wire() for c in batch]},
            },
        )

    # ─── session configuration ───────────────────────────────────────────

    def _config_request(self, params: Mapping[str, Any]) -> ConfigRequest:
        values = params.get("config")
        working_directory = params.get("workingDirectory")
        provider = params.get("provider")
        query = params.get("query")
        prop = params.get("property")
        return ConfigRequest(
            provider=provider if isinstance(provider, str) else None,
            working_directory=working_directory if isinstance(working_directory, str) else None,
            values=values if isinstance(values, Mapping) else {},
            property=prop if isinstance(prop, str) else None,
            query=query if isinstance(query, str) else "",
        )

    async def _resolve_session_config(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """What a session can be configured with, given what the client has chosen.

        Called repeatedly while the user sets a session up -- once per session in
        the measured VS Code trace -- and each answer is the **full** current
        property set, not a delta.

        A provider that does not implement `ConfiguresSessions` gets an empty
        schema rather than `MethodNotFound`. "This agent has nothing to
        configure" is a real answer; a refusal is indistinguishable from a
        broken host.
        """
        provider = self._provider_named(params.get("provider"))
        if not isinstance(provider, ConfiguresSessions):
            return {"schema": {"type": "object", "properties": {}}, "values": {}}

        resolved = await provider.resolve_config(self._config_request(params))
        schema: dict[str, Any] = {
            "type": "object",
            "properties": dict(resolved.properties),
        }
        if resolved.required:
            schema["required"] = list(resolved.required)
        return {"schema": schema, "values": dict(resolved.values)}

    async def _session_config_completions(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Values for a property whose schema declared `enumDynamic`.

        Answered with an empty list rather than refused when the provider does
        not implement it: a client only asks for a property whose schema *it was
        given*, so the honest failure is "no matches", not "no such method".
        """
        request = self._config_request(params)
        if request.property is None:
            raise errors.invalid_params("property is required")
        provider = self._provider_named(params.get("provider"))
        if not isinstance(provider, ConfiguresSessions):
            return {"items": []}

        items = await provider.complete_config(request)
        return {
            "items": [
                {
                    "value": item.value,
                    "label": item.label,
                    **({"description": item.description} if item.description else {}),
                }
                for item in items
            ]
        }

    async def _session_config_for(self, params: Mapping[str, Any]) -> dict[str, Any] | None:
        """`SessionState.config` for a session about to be created.

        The client has already walked `resolveSessionConfig` and passes what it
        settled on as `createSession.config`; the schema comes from the provider
        so the two agree. Values are filtered through the schema for the same
        reason a `root/configChanged` is: a value with no property is invisible
        to a client and unsettable, so publishing it only misleads.
        """
        provider = self._provider_named(params.get("provider"))
        if not isinstance(provider, ConfiguresSessions):
            return None
        resolved = await provider.resolve_config(self._config_request(params))
        if not resolved.properties:
            return None
        chosen = params.get("config")
        values = dict(resolved.values)
        if isinstance(chosen, Mapping):
            values.update(
                {k: v for k, v in chosen.items() if isinstance(k, str) and k in resolved.properties}
            )
        return {
            "schema": {"type": "object", "properties": dict(resolved.properties)},
            "values": values,
        }

    def _validate_session_config(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Gate `session/configChanged`, which is client-dispatchable.

        Same shape as the root gate, against the schema this session was created
        with. `sessionMutable` is the protocol's own marker for "the user may
        change this after creation"; without it a property is a creation-time
        choice and changing it later would leave the agent configured one way
        and the state saying another.
        """
        state = self.sequencer.state_of(channel)
        config = state.get("config") if isinstance(state, Mapping) else None
        schema = config.get("schema") if isinstance(config, Mapping) else None
        properties = schema.get("properties") if isinstance(schema, Mapping) else None
        if not isinstance(properties, Mapping):
            return "this session publishes no configuration"

        values = action.get("config")
        if not isinstance(values, Mapping):
            return "config must be an object"
        for key, value in values.items():
            prop = properties.get(key) if isinstance(key, str) else None
            if not isinstance(prop, Mapping):
                return f"{key!r} is not a configurable property"
            if not prop.get("sessionMutable"):
                return f"{key!r} cannot be changed after the session is created"
            if not type_matches(prop, value):
                return f"{key!r} does not accept that value"
            if not self.policy.may_set_root_config(connection.info, key, value):
                return f"{key!r} rejected by policy"
        if action.get("replace"):
            return "replacing the whole config is not permitted"
        return None

    def _validate_chat_config(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Gate `chat/configChanged` (1.1.0), which is client-dispatchable.

        The values are checked against the chat's effective schema (its own, else
        the owning session's), and only a property marked `chatMutable` may be set
        on one chat: "Every other property is changed on the session with
        `session/configChanged`." The reducer checks nothing. `replace` is
        allowed, unlike on the session: replacing the values with ones that omit
        a property puts that property back to its schema default -- not to the
        session's value, which a chat no longer follows.
        """
        session = self._session_for(channel)
        if session is None or channel not in session.chat_uris:
            return "not a chat of a session on this host"
        # The chat's own schema if it has one, else the session's: "a chat with
        # its own `schema` does not use the session's config at all".
        schema = effective_schema(
            self.sequencer.state_of(channel), self.sequencer.state_of(session.uri)
        )
        properties = schema.get("properties") if isinstance(schema, Mapping) else None
        if not isinstance(properties, Mapping):
            return "this session publishes no configuration"

        values = action.get("config")
        if not isinstance(values, Mapping):
            return "config must be an object"
        for key, value in values.items():
            prop = properties.get(key) if isinstance(key, str) else None
            if not isinstance(prop, Mapping):
                return f"{key!r} is not a configurable property"
            if prop.get("chatMutable") is not True:
                return f"{key!r} cannot be set per chat"
            if not type_matches(prop, value):
                return f"{key!r} does not accept that value"
            if not self.policy.may_set_root_config(connection.info, key, value):
                return f"{key!r} rejected by policy"
        return None

    def _pending_rejection(
        self, channel: str, state: Mapping[str, Any], action: Mapping[str, Any]
    ) -> str | None:
        """Gate a client's `chat/pendingMessageSet` / `chat/pendingMessageRemoved`.

        Since 1.1.0 both kinds share `queuedMessages`, and the drain only knows
        `steering` and `queued`: an entry of any other kind would sit in the
        list forever, consumed by nothing. A removal must name an entry that is
        there under that kind -- "Server SHOULD reject the action; the reducer
        is a no-op" -- and neither may touch an id already handed to the agent.
        """
        kind = action.get("kind")
        if kind not in (_PENDING_STEERING, _PENDING_QUEUED):
            return "kind must be 'steering' or 'queued'"
        identifier = action.get("id")
        session = self._session_for(channel)
        if (
            isinstance(identifier, str)
            and session is not None
            and identifier in session.handed_off.get(channel, ())
        ):
            return _ALREADY_DELIVERED
        if action.get("type") == "chat/pendingMessageRemoved" and not any(
            entry_kind == kind and js.strict_equal(entry.get("id"), identifier)
            for entry_kind, entry in _pending_entries(state)
        ):
            return "no pending message with that id and kind"
        return None

    def _worker_chat_rejection(
        self, channel: str, state: Mapping[str, Any], action: Mapping[str, Any]
    ) -> str | None:
        """Gate client input on a worker chat; ask the agent about steering anywhere.

        A worker chat (`session.provider_chats`) only ever runs
        `ProviderChat.run_turn`: the agent starts its turns, and the one thing a
        client can add is steering for the turn that is running. Anything else
        would reach the provider's `send_user_message`, which knows nothing of
        the chat. `interactivity` ('read-only' means "user can watch but not send
        messages") is honoured, and a provider that implements `GatesSteering`
        may refuse a steering message for any chat.
        """
        action_type = action.get("type")
        session = self._session_for(channel)
        if session is None:
            return None
        agent = self._agent_for(session, channel)
        worker = channel in session.provider_chats
        steering = (
            action_type == "chat/pendingMessageSet" and action.get("kind") == _PENDING_STEERING
        )
        if worker:
            if action_type == "chat/turnStarted":
                return "a worker chat's turns are started by its agent"
            if action_type == "chat/pendingMessageSet" and not steering:
                return "a worker chat takes only steering messages"
            if steering:
                if state.get("interactivity") in ("read-only", "hidden"):
                    return "this worker chat is read-only"
                if state.get("activeTurn") is None:
                    return "no turn is running in this worker chat to steer"
        if steering and isinstance(agent, GatesSteering):
            reason = agent.steering_rejection(channel)
            if reason:
                return reason
        if steering and worker and not isinstance(agent, SteersTurns):
            return "this agent cannot take steering"
        return None

    def _validate_review(self, channel: str) -> str | None:
        """Reject review on a changeset that never advertised it.

        "Requires the changeset to advertise `capabilities.review`." The reducer
        enforces nothing -- the changeset channel has no validation table at all
        -- so a peer could otherwise mark files reviewed on a changeset whose
        client renders no review UI, and the flag would sit in state unexplained.
        """
        for session in self._sessions.values():
            entry = session.changesets.get(channel)
            if entry is not None:
                return None if entry.reviewable else "this changeset is not reviewable"
        return "unknown changeset"

    #: Which park each tool-resolving action may answer. A `toolCallId` names a
    #: park but NOT what that park is waiting for, and the two requests are
    #: answered by different actions: `SessionToolConfirmationRequest` says
    #: "Respond by dispatching `chat/toolCallConfirmed`",
    #: `SessionToolClientExecutionRequest` says "Execute and report the result
    #: by dispatching `chat/toolCallComplete`". Crossing them woke a provider
    #: with a value that meant something else entirely -- a refusal arriving as
    #: an empty success, or a result read as an approval and the tool then run
    #: for real underneath it.
    _PARK_ANSWERED_BY: Final = {
        "chat/toolCallConfirmed": {"confirm"},
        "chat/toolCallComplete": {"clienttool"},
    }

    def _tool_park_rejection(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Whether this peer may answer this tool call, in this way.

        Returns a reason, or None to accept. A call the host is not parked on at
        all is left alone here -- `_validate_client_action` already refuses that
        by id, and a server-side tool's confirmation is not ownership-gated.
        """
        action_type = action.get("type")
        request_id = self.pending.id_for_key(action.get("toolCallId"), channel=channel)
        if request_id is None:
            return None
        park = self.pending.get(request_id)
        if park is None:
            return None

        expected = self._PARK_ANSWERED_BY.get(str(action_type), set())
        if park.kind not in expected:
            if park.kind == "clienttool":
                return "that tool call is already running; execute it and report the result"
            return "that tool call is awaiting confirmation, not a result"

        # "The server SHOULD reject this action if the dispatching client does
        # not match the contributor's `clientId`" -- and it is only a rule for a
        # call a CLIENT owns. A server-side tool has no contributor and anyone
        # the policy admits may confirm it.
        if (
            park.kind == "clienttool"
            and park.owner is not None
            and connection.client_id != park.owner
        ):
            return "only the owning client may report that tool call's result"
        return None

    def _validate_truncate(self, channel: str) -> str | None:
        """Refuse to rewind a transcript the agent will still remember.

        The reducer drops the turns, so edit-and-resend *looks* right without a
        provider that can forget them -- and that is the problem. The user is
        shown a conversation being rewound, acts as though it was, and the agent
        answers from a history nobody can see any more.

        Refusing is stricter than the spec, which gates `chat/truncated` on
        nothing. It is the same choice made everywhere else here: a visible
        refusal beats a silent lie, and this is the one gap in the parity list
        where the user is actively misinformed rather than merely underserved.
        """
        session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
        if session is None:
            return None
        if isinstance(self._agent_for(session, channel), TruncatesHistory):
            return None
        return "this agent cannot forget part of a conversation"

    def _validate_root_config(
        self, connection: Connection, action: Mapping[str, Any]
    ) -> str | None:
        """Gate `root/configChanged`, which is client-dispatchable.

        The schema is the gate, not the policy: an unknown key, a read-only one,
        or a value of the wrong type is refused whatever policy the embedder
        supplied -- and permissive policies are the norm on loopback. Policy is
        asked last, for the decisions a schema cannot express.
        """
        if self.root_config is None:
            # No schema published, so nothing is configurable. The reducer would
            # drop this anyway; rejecting says so out loud.
            return "this host publishes no configuration"
        config = action.get("config")
        if not isinstance(config, Mapping):
            return "config must be an object"
        for key, value in config.items():
            if not isinstance(key, str):
                return "config keys must be strings"
            rejection = self.root_config.rejection(key, value)
            if rejection is not None:
                return rejection
            if not self.policy.may_set_root_config(connection.info, key, value):
                return f"{key!r} rejected by policy"
        # `replace: true` drops every key the action omits, including ones this
        # peer could not have set. Refused: a merge expresses every legitimate
        # intent, and this does not.
        if action.get("replace"):
            return "replacing the whole config is not permitted"
        return None

    # ─── active clients ──────────────────────────────────────────────────

    async def _retire_active_client(self, connection: Connection) -> None:
        """Drop a departed client from every session that listed it.

        "The server SHOULD automatically dispatch that removal when an active
        client disconnects." Without it the session keeps advertising tools
        nobody can execute, and a provider that picks one waits forever for a
        result from a socket that is gone.
        """
        client_id = connection.client_id
        if not client_id:
            return
        for session in list(self._sessions.values()):
            state = self.sequencer.state_of(session.uri)
            if not isinstance(state, Mapping):
                continue
            clients = state.get("activeClients")
            if not isinstance(clients, list):
                continue
            if not any(
                isinstance(entry, Mapping) and entry.get("clientId") == client_id
                for entry in clients
            ):
                continue
            if client_id in session.active_publishers and session.active_publishers[
                client_id
            ] != self._principal_of(connection):
                # Another principal's entry that merely shares the asserted id.
                continue
            session.active_publishers.pop(client_id, None)
            await self.sequencer.publish(
                session.uri,
                {"type": "session/activeClientRemoved", "clientId": client_id},
            )
            await self._tell_active_clients(session)
            await self._fail_client_tools(session, client_id, "the client disconnected")

    async def _tell_active_clients(self, session: _Session) -> None:
        """Tell the agent who can run tools for it now (`FollowsActiveClients`).

        The whole list, read back from state after the reducer, for the same
        reason as the folders: an agent re-deriving it from one action would be
        a second reducer that could disagree. Told before a departed client's
        calls are failed, so an adapter never offers a tool whose owner is gone.
        """
        state = self.sequencer.state_of(session.uri)
        clients = state.get("activeClients") if isinstance(state, Mapping) else None
        # Every agent of the session: a guest's turns may call a client's tools too.
        for agent in self._all_agents(session):
            if not isinstance(agent, FollowsActiveClients):
                continue
            try:
                await agent.active_clients_changed(
                    [c for c in clients or () if isinstance(c, Mapping)]
                )
            except Exception:
                _log.exception("active_clients_changed failed for %s", session.uri)

    async def _fail_client_tools(self, session: _Session, client_id: str, reason: str) -> None:
        """End every tool call this client was asked to run.

        "When removing a client, the host SHOULD also cancel that client's
        in-flight tool calls ... by dispatching `chat/toolCallComplete` with
        `result.success = false`."

        Without it the call is unanswerable by construction: only its owner may
        report a result and its owner is gone. `session/inputNeeded` goes on
        advertising a `toolClientExecution` nobody can satisfy, the session is
        pinned at `InputNeeded`, the provider waits on a future that will never
        resolve, and the park outlives `disposeSession`.

        The completion is PUBLISHED before the park is resolved, so state and
        the provider agree -- the same ordering rule as every other resolution
        (ADR 0005).
        """
        for park in self.pending.owned_by(client_id):
            if park.kind != "clienttool" or park.channel is None or park.key is None:
                continue
            with contextlib.suppress(Exception):
                await self.sequencer.publish(
                    park.channel,
                    {
                        "type": "chat/toolCallComplete",
                        "turnId": _turn_id_of(self.sequencer.state_of(park.channel)),
                        "toolCallId": park.key,
                        "result": {
                            "success": False,
                            "content": [{"type": "text", "text": reason}],
                            "pastTenseMessage": reason,
                        },
                    },
                )
            if self.pending.resolve(park.id, RequestOutcome(response="decline", payload=None)):
                with contextlib.suppress(Exception):
                    await self._retract_input_needed(session, park.id)

    # ─── working directories ─────────────────────────────────────────────

    def _multiroot(self, provider: AgentProvider) -> Mapping[str, Any] | None:
        """`AgentCapabilities.multipleWorkingDirectories`, or ``None``.

        Absent means "clients MUST NOT mutate a session's or chat's
        working-directory set and MUST NOT set more than one entry" -- a client
        MUST that only the host can actually enforce.
        """
        capability = provider.agent.capabilities.get("multipleWorkingDirectories")
        return capability if isinstance(capability, Mapping) else None

    def _admit_working_directories(
        self,
        connection: Connection | None,
        session: str,
        params: Mapping[str, Any],
        *,
        principal: str | None = None,
    ) -> list[str]:
        """The directories `createSession` may seed, after capability and policy.

        *principal* stands in for the connection when there is none -- an
        automation run, whose folders are asked about again for the owner
        (`_may_grant_for`) rather than trusted from when they were saved.
        """
        requested = [d for d in params.get("workingDirectories") or () if isinstance(d, str)]
        asked = bool(requested)
        # Anything the resource provider will not serve is dropped HERE, before
        # it can become the session's working directory. Necessary because the
        # ancestor chain of the served root is deliberately walkable
        # (`resources._strict_ancestor`) so a client's directory picker can
        # traverse it -- and a picker that can traverse a directory will let
        # the user CHOOSE it. Accepting one produces a session whose every
        # subsequent resource call is refused: a working directory the host
        # cannot read is worse than no working directory, because the client
        # has no way to tell the difference until each probe fails.
        servable = [d for d in requested if self._inside_the_jail(d)]
        if len(servable) != len(requested):
            # Logged, never silent. A session that quietly loses its working
            # directory is indistinguishable from one that never had it, and
            # the operator is the only person who can tell whether the client
            # asked for the wrong thing or --serve-directory is too narrow.
            _log.warning(
                "dropped %d working director%s outside the served root: %s",
                len(requested) - len(servable),
                "y" if len(requested) - len(servable) == 1 else "ies",
                [d for d in requested if d not in servable],
            )
        requested = servable
        if asked and not requested and self.default_directory is not None:
            # Fall back to the served root. A session with NO working directory
            # is not merely cosmetic: the client builds `folders[0]` -- and
            # therefore `gitRepository` and the `hasGitRepository` context key --
            # from `summary.workingDirectories[0]`, and the changeset picker is
            # gated on that key. With none, the dropdown that switches between
            # changesets does not render at all, so only the first changeset is
            # ever reachable.
            #
            # This is exactly the common path: VS Code sends `file:///` when it
            # has no better answer, the jail correctly refuses it, and the
            # session ends up with nothing.
            #
            # Only for a client that asked for a folder and was refused one. A
            # client that names none is asking for a session with no folder (a
            # plain chat); the agent decides what that may touch, and filling in
            # the root would hand it the whole served tree instead.
            requested = [self._fallback_directory()]
        if self._multiroot(self._provider_named(params.get("provider"))) is None:
            # "Servers without that capability treat only the first entry as the
            # session's working directory and ignore the rest." Truncate rather
            # than refuse: the spec makes this the server's defined behaviour,
            # not an error.
            requested = requested[:1]
        return [
            directory
            for directory in requested
            if (
                self.policy.may_grant_working_directory(connection.info, session, directory)
                if connection is not None
                else self._may_grant_for(principal, session, directory)
            )
        ]

    def _may_grant_for(self, principal: str | None, session: str, directory: str) -> bool:
        """`may_grant_working_directory` with no connection: an automation run's.

        The folders were checked against the connection that saved the
        definition, but a run starts later -- possibly much later, after the
        owner lost access -- and a definition saved before that check existed
        was never checked at all. So the policy's optional
        `may_grant_working_directory_for` is asked again, for the owner. A
        policy that tells people apart (`principal_of`) but has no such hook
        may restrict folders by who, and nothing here can ask it: the run gets
        none. One with no principals at all already answered at save time.
        A raise refuses.
        """
        hook = getattr(self.policy, "may_grant_working_directory_for", None)
        if callable(hook):
            try:
                return bool(hook(principal, session, directory))
            except Exception:
                _log.warning(
                    "policy.may_grant_working_directory_for failed; refusing", exc_info=True
                )
                return False
        return not callable(getattr(self.policy, "principal_of", None))

    def _fallback_directory(self) -> str:
        """The advertised default directory, or the primary root for a named-roots host.

        A named-roots host advertises the virtual top (`file:///`) for a picker
        to open at. Served as "the primary root" by its resource provider, but
        as a session's working directory it names the filesystem's own top to
        anything that reads it literally (an agent's cwd). Its primary root is
        the folder that is meant. A single-root host is unchanged.

        The primary root is spelled the way clients see it (`Roots.tree_uri`):
        `file:///src` in the tree layout, the real URI in the real layout. The
        real spelling in a tree (`file:///E:/src`) is servable here, but a
        gateway shows it as `/<node>/E:/src`, a path the tree does not have, so
        a client could not open the session's folder -- and offered it again,
        to be refused again, for every session after it. Providers turn the
        tree URI back into the real path (`Roots.real_path`) for the agent.
        """
        assert self.default_directory is not None
        roots = getattr(self.resources, "roots", None)
        primary = getattr(roots, "primary", None)
        if getattr(roots, "is_named", False) and isinstance(primary, Path):
            tree_uri = getattr(roots, "tree_uri", None)
            spelled = tree_uri(primary) if callable(tree_uri) else None
            candidate = spelled if isinstance(spelled, str) else primary.as_uri()
            if self._inside_the_jail(candidate):
                return candidate
        return self.default_directory

    def _inside_the_jail(self, uri: str) -> bool:
        """Whether the installed resource provider would actually serve this.

        Feature-detected rather than assumed: a provider that is not a rooted
        filesystem jail (an in-memory store, a git object database) has no
        `root` to compare against and is trusted with whatever it was given.

        Note this is stricter than "resolves": strict ancestors of the root
        resolve, so a directory picker can walk to it, but nothing under them
        is served. A caller asking whether it may READ needs this answer, not
        the resolvable one.
        """
        # A jail that can answer for itself does: the Windows one compares
        # drive-aware and case-insensitively, which the POSIX paths below
        # cannot - `G:\\llm\\proj` would never be "under" `G:\\llm` as a
        # PurePosixPath, and the folder a user picked was silently dropped.
        serves = getattr(self.resources, "serves", None)
        if callable(serves):
            return bool(serves(uri))
        root = getattr(self.resources, "root", None)
        if root is None:
            return True
        try:
            path = PurePosixPath(path_from_file_uri(uri))
        except errors.AhpError:
            # Not a `file:` URI at all. Not this jail's business to judge.
            return True
        return path == PurePosixPath(root) or path.is_relative_to(PurePosixPath(root))

    def _validate_working_directory_action(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Enforce the multiroot MUSTs the reducers deliberately do not.

        Upstream is explicit that these live here: "the pure reducers apply these
        mutations verbatim ... the `immutablePrimary` guarantee therefore lives
        at the dispatch-validation / host-acceptance layer, not in the reducer".
        """
        multiroot = self._multiroot(self._provider_of_channel(channel))
        if multiroot is None:
            return "this agent does not advertise multipleWorkingDirectories"

        directory = action.get("directory")
        if not isinstance(directory, str):
            return "directory must be a string"

        if action["type"] == "session/workingDirectorySet":
            if not self._inside_the_jail(directory):
                # The same jail `createSession` applies (`_admit_working_directories`):
                # a folder added later is exactly as much tool access as one
                # chosen at creation, and must not be a way around it.
                return "that directory is outside the served folders"
            if not self.policy.may_grant_working_directory(connection.info, channel, directory):
                return REJECTED_BY_POLICY
            return None

        state = self.sequencer.state_of(channel)
        existing = state.get("workingDirectories") if isinstance(state, Mapping) else None
        is_primary = isinstance(existing, list) and bool(existing) and existing[0] == directory
        # `primaryReplacement` wins over `immutablePrimary` when both are
        # advertised: "clients that recognize this capability MUST allow a
        # targeted replacement even when `immutablePrimary` is also `true`".
        replaceable = bool(multiroot.get("primaryReplacement"))

        if action["type"] == "session/workingDirectoryReplaced":
            replacement = action.get("replacement")
            if not isinstance(replacement, str):
                return "replacement must be a string"
            if is_primary and not replaceable:
                # "Replacing index `0` additionally requires primaryReplacement;
                # clients MUST NOT target an immutable primary."
                return "the primary working directory is not replaceable"
            if not self._inside_the_jail(replacement):
                return "that directory is outside the served folders"
            # A replacement grants tool access to a directory the session did
            # not have, exactly as a set does, so it answers to the same policy.
            if not self.policy.may_grant_working_directory(connection.info, channel, replacement):
                return REJECTED_BY_POLICY
            return None

        # session/workingDirectoryRemoved. "A host MAY decline to apply the
        # removal (e.g. the immutable primary at index 0), leaving the set
        # unchanged" -- declined loudly, so the client reverts its optimistic
        # prediction instead of showing a directory that is still in use. A
        # replaceable primary is protected too: "the host MUST reject such a
        # removal, leaving the protected slot intact".
        if is_primary and replaceable:
            return "the primary working directory can only be replaced, not removed"
        if is_primary and multiroot.get("immutablePrimary"):
            return "the primary working directory is immutable"
        return None

    def _validate_chat_working_directory_action(
        self, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """`chat/workingDirectorySet` / `...Removed`: a chat's folder subset.

        "`directory` MUST be one of the owning session's
        `SessionState.workingDirectories`; a host MUST reject a directory that
        is not. Only valid when the agent advertises
        `AgentCapabilities.multipleWorkingDirectories`." The capability gates
        removal too: without it "clients MUST NOT mutate a session's or chat's
        working-directory set". A removal is otherwise always accepted -- it
        is idempotent, "a no-op when it is not present", and it only narrows.

        No policy question: the session's set has already been through
        `may_grant_working_directory`, and a subset grants nothing new.
        """
        session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
        if session is None:
            return "no such chat"
        if self._multiroot(self._provider_of_chat(session, channel)) is None:
            return "this agent does not advertise multipleWorkingDirectories"
        directory = action.get("directory")
        if not isinstance(directory, str):
            return "directory must be a string"
        if action.get("type") == "chat/workingDirectorySet":
            state = self.sequencer.state_of(session.uri)
            owned = state.get("workingDirectories") if isinstance(state, Mapping) else None
            if not isinstance(owned, list) or not any(
                js.strict_equal(entry, directory) for entry in owned
            ):
                return "that directory is not one of the session's working directories"
        return None

    def _resume_rejection(
        self, channel: str, state: Mapping[str, Any], action: Mapping[str, Any]
    ) -> str | None:
        """Accept `chat/turnResume` only where it can do what it says.

        The spec's preconditions, checked as the reducer checks them: "The
        turn MUST be the latest turn, its state MUST be `error`, and its final
        response part MUST be a resumable error" (`ChatTurnResumeAction`), and
        no turn may be active. The reducer would silently no-op otherwise;
        rejecting is what lets the client revert its optimistic reopening.

        And the host's own: the session's agent must be able to resume
        (`ResumesTurns`). A restored session whose agent has not come back
        yet is given the benefit of the doubt when its provider can resume
        sessions -- the error part was marked resumable by an agent that
        could -- and if the agent returns without the ability, the reopened
        turn is failed again, not left hanging.
        """
        session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
        if session is None:
            return "no such chat"
        if channel in session.provider_chats:
            # A worker chat's turns are the provider's callbacks; there is no
            # agent conversation behind them to resume.
            return "a worker chat's turns cannot be resumed"
        agent = self._agent_for(session, channel)
        if agent is not None and not isinstance(agent, ResumesTurns):
            return "this agent cannot resume a failed turn"
        if agent is None and not isinstance(
            self._provider_of_chat(session, channel), ResumableAgentProvider
        ):
            return "this agent cannot resume a failed turn"
        if state.get("activeTurn") is not None:
            return "a turn is already active"
        turns = state.get("turns")
        latest = turns[-1] if isinstance(turns, list) and turns else None
        if not isinstance(latest, Mapping) or not js.strict_equal(
            latest.get("id"), action.get("turnId")
        ):
            return "turnId does not name the chat's latest turn"
        if latest.get("state") != "error":
            return "the latest turn did not fail"
        parts = latest.get("responseParts")
        final = parts[-1] if isinstance(parts, list) and parts else None
        if (
            not isinstance(final, Mapping)
            or final.get("kind") != "error"
            or final.get("resumable") is not True
        ):
            return "the latest turn's error is not resumable"
        return None

    def _chat_attachment_rejection(self, connection: Connection, message: Any) -> str | None:
        """Refuse a message whose `MessageChatAttachment` cannot be resolved.

        "The host MUST reject an attachment that references an unknown chat,
        specifies an unknown, active, or non-retained `endTurn`"
        (`chat-channel.md`, Pulling a chat into another chat). A chat the
        connection may not see is answered as unknown: the attachment would
        otherwise feed another user's transcript to this user's agent, and a
        different refusal would confirm that the chat exists.

        "When the referenced chat has no completed retained turns ... the host
        MUST NOT reject the attachment on that basis" -- so an attachment with
        no `endTurn` is always accepted here, and pinned afterwards.
        """
        attachments = message.get("attachments") if isinstance(message, Mapping) else None
        for attachment in attachments if isinstance(attachments, list) else []:
            if not isinstance(attachment, Mapping) or attachment.get("type") != "chat":
                continue
            resource = attachment.get("resource")
            if (
                not isinstance(resource, str)
                or self.sequencer.reducer_of(resource) != "chat"
                or not self.policy.may_see_channel(connection.info, resource)
            ):
                return "a chat attachment names an unknown chat"
            if "endTurn" not in attachment:
                continue
            end_turn = attachment["endTurn"]
            state = self.sequencer.state_of(resource)
            turns = state.get("turns") if isinstance(state, Mapping) else None
            # The retained `turns` hold exactly the completed ones: an active
            # turn lives in `activeTurn`, a pruned one is gone -- so one
            # membership test covers "unknown, active, or non-retained".
            retained = turns if isinstance(turns, list) else []
            if not isinstance(end_turn, str) or not any(
                isinstance(turn, Mapping) and js.strict_equal(turn.get("id"), end_turn)
                for turn in retained
            ):
                return "a chat attachment's endTurn is not a completed turn of that chat"
        return None

    def _pin_chat_attachments(self, message: Mapping[str, Any]) -> Mapping[str, Any]:
        """*message* with every chat attachment's `endTurn` pinned.

        "When `endTurn` is omitted, the host MUST resolve and pin the
        referenced chat's latest completed turn when accepting the message
        ... Later turns do not change the context represented by an
        already-sent attachment." Pinned INTO the accepted message, so the
        bound is in the transcript every client sees and in the state a
        restart restores -- not in host memory. The latest completed turn is
        the last retained one; with none, the attachment stays unpinned and
        resolves to an empty transcript.

        Returns *message* itself when there is nothing to pin.
        """
        attachments = message.get("attachments")
        if not isinstance(attachments, list):
            return message
        pinned: list[Any] = []
        changed = False
        for attachment in attachments:
            if (
                isinstance(attachment, Mapping)
                and attachment.get("type") == "chat"
                and "endTurn" not in attachment
                and isinstance(attachment.get("resource"), str)
            ):
                state = self.sequencer.state_of(attachment["resource"])
                turns = state.get("turns") if isinstance(state, Mapping) else None
                latest = turns[-1] if isinstance(turns, list) and turns else None
                if isinstance(latest, Mapping) and isinstance(latest.get("id"), str):
                    pinned.append({**attachment, "endTurn": latest["id"]})
                    changed = True
                    continue
            pinned.append(attachment)
        return {**message, "attachments": pinned} if changed else message

    def _copy_turns(self, chat_uri: str, turn_id: Any) -> list[Any]:
        """The source chat's turns up to and INCLUDING *turn_id*, deep-copied.

        "The server populates the new session with content from the source
        session up to and including the response of the specified turn"
        (`SessionForkSource`). Deep-copied because the result is "an
        independent copy": sharing the turn objects would make an edit in one
        session appear in the other.

        A `turn_id` that names no turn is `InvalidParams` rather than a silent
        empty copy -- claiming to have branched from a turn that does not exist
        is the same class of lie as returning success for a fork that copied
        nothing. An ABSENT id copies the whole chat, which is what VS Code's
        `/fork` command asks for: it forks at the last turn.

        Note the stored turn's identity field is `id`; only the ACTION that
        creates it carries `turnId`.
        """
        state = self.sequencer.state_of(chat_uri)
        turns = state.get("turns") if isinstance(state, Mapping) else None
        if not isinstance(turns, list):
            return []
        if turn_id is None:
            return copy.deepcopy(turns)
        if not isinstance(turn_id, str):
            raise errors.invalid_params("fork turnId must be a string")
        for index, turn in enumerate(turns):
            if isinstance(turn, Mapping) and turn.get("id") == turn_id:
                return copy.deepcopy(turns[: index + 1])
        raise errors.invalid_params(f"no such turn in the source chat: {turn_id}")

    def _fork_source(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> tuple[_Session, list[Any]] | None:
        """Resolve `createSession.fork`, or ``None`` when it is absent.

        LEGACY: 0.9.0 removed session-level forking from `createSession` in
        favour of chat forking (`createChat` with a `fork` source), so a 0.9.0
        client never sends this. It stays for the 0.7.0 and 0.8.0 peers this
        host still negotiates -- VS Code's `/fork` among them.

        Until this existed the parameter was read by nobody: `createSession`
        accepted a fork, answered success, and produced an EMPTY session. A
        silent no-op is the worst available outcome -- the user watches their
        conversation not come across and has nothing to report.
        """
        fork = params.get("fork")
        if fork is None:
            return None
        if not isinstance(fork, Mapping):
            raise errors.invalid_params("fork must be an object")
        source_uri = fork.get("session")
        if not isinstance(source_uri, str):
            raise errors.invalid_params("fork.session is required")
        source = self._sessions.get(source_uri)
        if source is None:
            raise errors.session_not_found(source_uri)
        # A fork reads the source's whole transcript, so it is exactly as
        # sensitive as observing the channel -- and must be gated the same way,
        # or it becomes a way to read a session the connection may not see.
        if not self.policy.may_see_channel(connection.info, source_uri):
            raise errors.AhpError(-32009, f"Not permitted to observe {source_uri}")
        # `turnIndex` is accepted and ignored: it is not in the type, and a
        # client that sends one should not be failed over it.
        return source, self._copy_turns(source.chat_uri, fork.get("turnId"))

    async def _create_session(self, connection: Connection, params: Mapping[str, Any]) -> None:
        # Only the delegation kind is a client's to claim (ahp-py's interim kind,
        # docs/requests.md entry 12); `automation` stays host-only and any other
        # kind is ignored. It is the client's word, not verified.
        meta = params.get("_meta")
        origin = parse_delegation(meta.get(ORIGIN_META_KEY)) if isinstance(meta, Mapping) else None
        await self._new_session(connection, params, origin=origin)

    async def _new_session(
        self,
        connection: Connection | None,
        params: Mapping[str, Any],
        *,
        origin: Mapping[str, Any] | None = None,
        title: str | None = None,
        adopt_chat: str | None = None,
        principal: str | None = None,
        credentials: RunCredential | None = None,
    ) -> asyncio.Task[None]:
        """`createSession`, and the host creating one of its own.

        *adopt_chat* makes an existing chat channel the new session's default
        chat instead of minting one -- `moveChat` to a `newSession`. Its
        channel, state and ownership are kept as they are.

        `connection` is `None` only for an automation run: the host is the
        creator, so there is no peer to ask `Policy` about, no `activeClient`
        to check, and nothing to fork. Who may make the host do this was
        decided when the automation was created -- `Policy.may_dispatch` on
        `automation/createRequested`. The working-directory jail still applies.

        *principal* is for that no-connection case only: an automation run's
        session belongs to the automation's owner, so a policy that partitions
        by owner lets them reach it. *credentials* is likewise for that case:
        what a `RunCredentials` hook supplied, handed to the provider's session
        context.

        Returns the bring-up task, which a caller that must wait for the
        session to be `ready` awaits.
        """
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        # The session URI is CLIENT-CHOSEN and opaque. Never parse or validate
        # its SHAPE: real clients use forms other than ahp-session:/<uuid>.
        #
        # But opaque is not the same as unowned. Checking `_sessions` alone let
        # a client name a channel this host had already registered for
        # something else -- an annotations channel, a chat, a terminal, or
        # `ahp-root://` itself -- and `register_channel` below would then
        # overwrite its state, with `disposeSession` dropping it outright.
        # Two ordinary commands from any admitted client permanently destroyed
        # the connection-level channel, and a client whose `subscribe` comes
        # back without a snapshot throws. Observed for real: a probe left the
        # running host serving session state on `ahp-root://`.
        #
        # So the check is against the sequencer, which knows every channel,
        # rather than against the session map, which knows only some of them.
        if channel in self._sessions or self.sequencer.has_channel(channel):
            raise errors.already_exists(channel)
        if connection is not None:
            verdict = self.policy.may_create_session(connection.info, params)
            if not verdict:
                self._audit("session.refused", connection, channel=channel, allowed=False)
                raise errors.AhpError(
                    -32009, policy_mod.reason_or(verdict, "Not permitted to create a session")
                )
        active_client = params.get("activeClient")
        if active_client is not None and (
            connection is None
            or not isinstance(active_client, Mapping)
            or not js.strict_equal(active_client.get("clientId"), connection.client_id)
        ):
            # "The `clientId` MUST match the `clientId` the creating client
            # supplied in `initialize`" (`commands-session.ts`), and the
            # reference host rejects the mismatch with InvalidParams
            # (`protocolServerHandler.ts:1188`). Unchecked, client B could
            # claim the active-client role AS client A: tool executions were
            # then addressed to a peer that never volunteered, and disconnect
            # cleanup (`_retire_active_client`) fired for the wrong one. An
            # entry with no clientId at all is rejected too, mirroring the
            # reference -- present-but-unaddressable is malformed, not
            # ignorable.
            raise errors.invalid_params(
                "createSession.activeClient.clientId must match the connection's clientId"
            )

        # Absence, not falsiness (invariant 5): `provider: ""` is a present
        # value naming a provider no agent answers to, and `or` silently
        # swapped in the default -- a session served by an agent the client
        # never asked for. Only a missing key (or explicit null, which the
        # optional-string schema reads as absent) selects the default.
        requested_provider = params.get("provider")
        provider_id = (
            requested_provider if requested_provider is not None else self.provider.agent.provider
        )
        if provider_id not in self.providers:
            # Checked rather than copied through. Unvalidated, a client could
            # name any string and the host would publish the session under it
            # while actually serving it with the default provider -- and the
            # session list, which groups by provider, would show rows under an
            # agent that does not exist.
            raise errors.provider_not_found(str(provider_id))
        forked = self._fork_source(connection, params) if connection is not None else None
        if forked is None:
            working_directories = self._admit_working_directories(
                connection, channel, params, principal=principal
            )
        else:
            # "Ignored for forked sessions -- a fork inherits its working
            # directories from the source session." An OVERRIDE, not a
            # fallback: VS Code computes and sends `workingDirectories` on the
            # fork call anyway, so honouring the client's would quietly diverge
            # the fork from its source.
            source_state = self.sequencer.state_of(forked[0].uri)
            inherited = (
                source_state.get("workingDirectories")
                if isinstance(source_state, Mapping)
                else None
            )
            working_directories = list(inherited) if isinstance(inherited, list) else []
        # Resolved BEFORE the channel is registered, which is forced by the
        # protocol rather than chosen: `session/configChanged` carries values
        # only, and the reducer no-ops entirely when `SessionState.config` is
        # absent. A schema that is not in the initial state can never be added.
        session_config = await self._session_config_for(params)
        if forked is not None:
            # The client sends no `config` on a fork, so a configurable
            # provider silently lost the user's answers on every one. Inherited
            # from the source, which is what "an independent copy" means for
            # everything else about the session.
            source_state = self.sequencer.state_of(forked[0].uri)
            if isinstance(source_state, Mapping) and "config" in source_state:
                session_config = copy.deepcopy(source_state["config"])
        chat_uri = adopt_chat if adopt_chat is not None else f"ahp-chat:/{uuid.uuid4()}"
        created_at = now_iso()
        session = _Session(
            uri=channel,
            chat_uri=chat_uri,
            provider_id=provider_id,
            # A fork carries its source's title. Read from the PUBLISHED
            # state, not from the source's `_Session.title`: that field is only
            # what the session was created with, and `session/titleChanged`
            # updates the channel without writing back to it. The client labels
            # a fork `forkedTitle || chatModel?.title || "Forked Session"`, so
            # a stale read here makes every fork of a renamed session read
            # "New Session".
            title=_published_title(self.sequencer.state_of(forked[0].uri))
            if forked is not None
            else title or _DEFAULT_SESSION_TITLE,
            created_at=created_at,
            content=self._content_store(),
            principal=self._principal_of(connection) if connection is not None else principal,
        )
        session.chat_uris.add(chat_uri)
        token = params.get("progressToken")
        session.publisher = _Publisher(self, session, token if isinstance(token, str) else None)
        self._sessions[channel] = session

        session_state: dict[str, Any] = {
            "provider": provider_id,
            "title": session.title,
            "status": _STATUS_IDLE,
            "lifecycle": "creating",
            # `createSession.activeClient` is how a client publishes the tools
            # it can execute on the agent's behalf. VS Code sends its ENTIRE
            # tool set here, with full input schemas (experiments.md E12e), and
            # a host that drops it is throwing away the one tool surface that
            # needs no filesystem API at all.
            "activeClients": _active_clients(params.get("activeClient")),
            "chats": [],
        }
        if working_directories:
            # Seeded rather than left absent: a chat subset "MUST already be in
            # the session's `workingDirectories`", and that check is unanswerable
            # against a set the host never recorded.
            session_state["workingDirectories"] = working_directories
        if session_config is not None:
            session_state["config"] = session_config
        if origin is not None:
            # `SessionMetadata.origin`: "Durable provenance ... when an
            # automation run created this session". Immutable, so seeded here
            # and never moved by an action.
            session_state["origin"] = dict(origin)
        await self.sequencer.register_channel(channel, session_state, "session")
        # Before the response goes out, so a policy that refuses unowned
        # channels never has a window in which the peer's own session is
        # unreachable.
        if connection is None:
            self._claim_for(principal, channel)
        self._channel_created(connection, channel)
        if adopt_chat is None:
            await self._register_default_chat(connection, session, forked, created_at)
        # "Each session owns at most one annotations channel. The channel URI is
        # derived from the session URI by appending `/annotations`."
        #
        # Registered even though this host produces no annotations, because a
        # client subscribing to an unregistered channel gets a result with no
        # `snapshot`, and VS Code's client THROWS on that rather than tolerating
        # it (`remoteAgentHostProtocolClient.ts:863-869`). It subscribes
        # unconditionally: the committed reconnect capture in
        # `tests/integration/fixtures/vscode-1.131-client-requests.json` carries
        # the annotations URI in `subscriptions`, so before this the failure
        # happened on every single connect.
        await self.sequencer.register_channel(
            session.annotations_uri, {"annotations": []}, "annotations"
        )
        self._channel_created(connection, session.annotations_uri, session=channel)

        # Bring-up runs after the response so the client can subscribe first.
        # Hold a reference: a bare create_task can be garbage-collected mid-flight.
        self._audit("session.created", connection, channel=channel)
        task = asyncio.create_task(
            self._bring_up(session, params, working_directories, forked, credentials)
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _register_default_chat(
        self,
        connection: Connection | None,
        session: _Session,
        forked: tuple[_Session, list[Any]] | None,
        created_at: str,
    ) -> None:
        chat_uri = session.chat_uri
        chat_state: dict[str, Any] = {
            "resource": chat_uri,
            # A CHAT's name, not the session's. `ChatState` inlines every
            # field of the catalogue entry, so the two have to agree -- and
            # `session.title` here made the default chat's tab read "New
            # Session", which is the name of the thing that contains it.
            "title": _DEFAULT_CHAT_TITLE,
            "status": _STATUS_IDLE,
            "modifiedAt": created_at,
            # THE point of a fork. The client reads the transcript off the
            # chat channel, so an empty list here is a fork that visibly
            # lost the conversation while every command reported success.
            "turns": forked[1] if forked is not None else [],
        }
        # A forked session's chat starts from the source session's default chat,
        # as a forked chat starts from its source.
        self._seed_chat(
            chat_state,
            self.sequencer.state_of(session.uri),
            forked[0].chat_uri if forked is not None else None,
        )
        await self.sequencer.register_channel(chat_uri, chat_state, "chat")
        self._channel_created(connection, chat_uri, session=session.uri)

    async def _bring_up(
        self,
        session: _Session,
        params: Mapping[str, Any],
        working_directories: Sequence[str],
        forked: tuple[_Session, list[Any]] | None = None,
        credentials: RunCredential | None = None,
    ) -> None:
        try:
            active_client = _active_clients(params.get("activeClient"))
            context = AgentSessionContext(
                principal=session.principal,
                credentials=credentials,
                publisher=session.publisher,
                session_uri=session.uri,
                chat_uri=session.chat_uri,
                provider_id=session.provider_id,
                # The ADMITTED list, not `params` again. Reading params here
                # bypassed both the capability truncation and the policy gate,
                # so the published SessionState and the provider's own context
                # disagreed about what the session may touch -- and the
                # provider got the wider of the two.
                working_directories=tuple(working_directories),
                # The provider is TOLD about the fork. Without this the host
                # publishes N turns of history the agent has never seen, and
                # the first reply after a fork answers with no context -- the
                # published state and the agent silently disagree.
                fork=(
                    ForkedFrom(
                        session_uri=forked[0].uri,
                        turns=tuple(forked[1]),
                        chat_uri=forked[0].chat_uri,
                        turn_id=_fork_turn_id(params),
                    )
                    if forked is not None
                    else None
                ),
                config=params.get("config") or {},
                meta=_meta_of(params),
                active_client_id=active_client[0]["clientId"] if active_client else None,
                client_tools=tuple(active_client[0]["tools"]) if active_client else (),
            )
            agent = await self._provider_of(session).create_session(context)
        except Exception as exc:
            await self.sequencer.publish(
                session.uri,
                {
                    "type": "session/creationFailed",
                    "error": {"message": f"{type(exc).__name__}: {exc}"},
                },
            )
            return
        await self._attach_agent(session, agent)
        await self._announce(session)

    async def _announce(self, session: _Session) -> None:
        """Tell root about a session whose agent is up, and make it ready."""
        summary = self._full_summary(session)
        # Remember what root was told, so the first `root/sessionSummaryChanged`
        # carries a real difference rather than restating the whole summary.
        session.published_summary = self._project_summary(session)
        await self.sequencer.notify(
            ROOT_URI, "root/sessionAdded", {"channel": ROOT_URI, "summary": summary}
        )
        await self.sequencer.publish(
            ROOT_URI,
            {"type": "root/activeSessionsChanged", "activeSessions": len(self._sessions)},
        )
        # Read from the chat channel, which for a new session holds the
        # defaults and for one adopted by `moveChat` holds what it already had.
        chat_summary, projected = self._chat_entry(session, session.chat_uri)
        session.published_chats[session.chat_uri] = projected
        await self.sequencer.publish(
            session.uri, {"type": "session/chatAdded", "summary": chat_summary}
        )
        await self.sequencer.publish(
            session.uri,
            {"type": "session/defaultChatChanged", "defaultChat": session.chat_uri},
        )
        # Customizations and tools are session STATE, so they are published as
        # actions before `ready` -- a client subscribing on ready then sees them
        # in its snapshot rather than racing for them.
        if isinstance(session.agent_session, DescribesSession):
            described = await session.agent_session.describe()
            if described.customizations:
                await self._replace_customizations(session, described.customizations)
            if described.server_tools:
                await self.sequencer.publish(
                    session.uri,
                    {"type": "session/serverToolsChanged", "tools": list(described.server_tools)},
                )

        await self.sequencer.publish(session.uri, {"type": "session/ready"})
        # Bring-up published customizations, tools and the chat catalogue, any of
        # which can move a summary field.
        await self._mirror_summary(session)
        # Persisted unconditionally, not just when the summary moved: a session
        # that exists is a session a client can come back to, and `_mirror_summary`
        # deliberately emits nothing when nothing changed -- which at bring-up is
        # exactly the case.
        await self._persist(session)

    async def _dispose_session(self, connection: Connection, params: Mapping[str, Any]) -> None:
        """Tear the session down, drop its channels, and tell the root channel.

        The spec: "the server tears down the session backend, drops associated
        subscriptions, and broadcasts `root/sessionRemoved`".
        """
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise errors.invalid_params("channel is required")
        session = self._sessions.get(channel)
        if session is None:
            raise errors.session_not_found(channel)
        if not self._may_manage(connection, channel):
            raise errors.AhpError(-32009, f"Not permitted to dispose {channel}")
        await self._teardown(session)

    async def _teardown(self, session: _Session) -> None:
        channel = session.uri
        await self._abandon_deliveries(session.chat_uris, "the run's session was removed")
        # While each turn's sink is still there to ask: a cancelled task takes its
        # runner with it, and the open reasoning run's duration with that.
        for chat in sorted(session.chat_uris):
            await self._finish_reasoning(chat)
        for task in session.running():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # After the tasks are down and before the channels go: a client
        # subscribed to a chat that was mid-turn otherwise sees the stream stop
        # with no terminal action on it, and goes on waiting for one. Disposing
        # a session is not a reason to strand every turn stream watching it.
        for mid_turn in [session.chat_uri, *sorted(session.chat_uris - {session.chat_uri})]:
            await self._end_stranded_turn(session, mid_turn)
        for agent in self._all_agents(session):
            # Deleted, not merely closed: `aclose` alone is also what a
            # shutdown does, and an agent living elsewhere too must tell them
            # apart. The guests' conversations go with the session's.
            await self._dispose_agent(agent, channel)
        session.guests.clear()

        del self._sessions[channel]
        for changeset_uri in session.changesets:
            # SAID, then dropped -- the same pre-teardown pattern as
            # `_end_stranded_turn` two loops up. "Existing subscriptions
            # receive `changeset/cleared` and the server unsubscribes them"
            # (changesets guide, lifecycle step 5): the reducer empties
            # `files` on it, so it is the terminal action a subscriber renders
            # as "this change set is gone" rather than a stream that silently
            # stops mid-list.
            await self.sequencer.publish(changeset_uri, {"type": "changeset/cleared"})
            await self.sequencer.drop_channel(changeset_uri)
            self._channel_dropped(changeset_uri)
        await self._drop_provider_terminals(session)
        for owned_chat in list(session.chat_uris):
            await self._remove_canvases(session, owned_chat)
        for owned_chat in session.chat_uris:
            await self.sequencer.drop_channel(owned_chat)
            self._channel_dropped(owned_chat)
        await self.sequencer.drop_channel(session.annotations_uri)
        self._channel_dropped(session.annotations_uri)
        await self.sequencer.drop_channel(channel)
        self._channel_dropped(channel)

        with contextlib.suppress(Exception):
            await self.store.delete(channel)
        await self.sequencer.notify(
            ROOT_URI, "root/sessionRemoved", {"channel": ROOT_URI, "session": channel}
        )
        await self.sequencer.publish(
            ROOT_URI,
            {"type": "root/activeSessionsChanged", "activeSessions": len(self._sessions)},
        )
        return

    async def _reconnect(self, connection: Connection, params: Mapping[str, Any]) -> dict[str, Any]:
        # `reconnect` establishes the connection when it arrives first. There is
        # no version to negotiate -- it carries no `protocolVersions` -- so we
        # adopt our most-preferred one. It also carries no credential: it
        # resumes on a client-asserted `clientId` alone, which is exactly why
        # admission is the Policy's decision and not this method's.
        first_request = not connection.initialized
        # Before replay: it is what decides which frames this peer may be sent.
        # A reconnect can be the FIRST request (invariant 16), so a client
        # re-advertises its extensions here.
        connection.extensions = connection.extensions | extensions_of(params)
        if CLIENT_EXTENSIONS_CAPABILITY in extensions_of(params):
            connection.ext_prefixes = client_ext_prefixes(params)
        if first_request:
            connection.client_id = _connection_identity(params.get("clientId"))
            connection.protocol_version = self.supported_versions[0]
            if not self.policy.authorize_connection(connection.info):
                self._audit("connection.refused", connection, allowed=False)
                raise errors.AhpError(-32009, "Connection refused by policy")

        # An id this host has never admitted gets `NotFound`, which is the
        # client's cue to start over: it catches exactly this code and issues a
        # fresh `initialize` ("Server forgot client X; initializing a fresh
        # connection"). Resuming a stranger instead looked successful and was
        # not -- `initialize` is the ONLY place the client assigns
        # `defaultDirectory`, so a host that always accepts a reconnect leaves
        # every client permanently browsing from `/`, with no way to discover
        # otherwise.
        #
        # Checked BEFORE the connection is marked initialized. A handshake is
        # `initialize` or a *successful* reconnect; marking first meant the
        # refusal left the connection admitted anyway -- every later command
        # sailed past the initialize-first gate on a connection that never
        # negotiated a version, and the audit log recorded a resumption that
        # was refused.
        if connection.client_id not in self._known_clients:
            raise errors.AhpError(-32008, "unknown clientId; initialize instead")
        if first_request:
            connection.initialized = True
            self._audit("connection.resumed", connection)

        # De-duplicated before anything else looks at it. `subscriptions` is
        # peer-supplied and the schema does not forbid repeats; `Sequencer.replay`
        # dedupes too, but `refused` and the policy calls are computed here.
        requested = list(
            dict.fromkeys(
                canonical_channel(uri)
                for uri in params.get("subscriptions") or []
                if isinstance(uri, str)
            )
        )
        # The client's own spelling of each channel, echoed back in the result
        # as `subscribe` and `initialize` do.
        spelled = {
            canonical_channel(uri): uri
            for uri in reversed(params.get("subscriptions") or [])
            if isinstance(uri, str)
        }
        # A model response is bound to the connection that made it and does not
        # survive it, so it is never resumed: it comes back as `missing`.
        allowed = [
            uri
            for uri in requested
            if not self._model_responses.knows(uri) and self._may_observe(connection, uri)
        ]
        # Refused channels are NOT silently dropped. `missing` is documented as
        # "subscriptions that cannot be resumed -- disposed sessions, or
        # resources the client may no longer observe", and a client uses it to
        # drop them from its local set. Filtering them out before `replay` sees
        # them tells the client nothing, so it keeps asking forever.
        refused = [uri for uri in requested if uri not in allowed]

        last_seen = params.get("lastSeenServerSeq")
        # `replay` registers this connection for what it resumes, and for
        # nothing else: a channel it reports `missing` must not stay subscribed
        # here, or the host says "drop this" and keeps delivering it -- to a URI
        # that a *different* client may later create a session on.
        result = await self.sequencer.replay(
            last_seen if isinstance(last_seen, int) else 0, allowed, subscriber=connection
        )
        # A telemetry channel is live but carries no state, so `replay` cannot
        # resume it and calls it missing. It is not gone: it exists for the life
        # of the host, this connection may see it, and `reconnect` returns no
        # `telemetry` map for the client to re-read -- so a client that dropped
        # it on the host's say-so could never get back to it. Re-registered and
        # struck from `missing` instead.
        advertised = set(self.telemetry.values())
        resumed_stateless = [uri for uri in allowed if uri in advertised]
        for uri in resumed_stateless:
            await self.sequencer.subscribe(connection, uri)
        # Refused channels join `missing` on the REPLAY arm only.
        # `ReconnectSnapshotResult` is `{type, snapshots}` -- `missing` exists
        # solely on `ReconnectReplayResult` -- and on the snapshot arm absence
        # from `snapshots` is already the drop signal a client acts on (the
        # reference client's snapshot branch reads nothing else,
        # `remoteAgentHostProtocolClient.ts:_applyReconnectResult`).
        if result.get("type") == "replay":
            missing = [uri for uri in result.get("missing", []) if uri not in resumed_stateless]
            result["missing"] = [*missing, *refused]
            result["missing"] = [spelled.get(uri, uri) for uri in result["missing"]]
        snapshots = result.get("snapshots")
        if isinstance(snapshots, list):
            result["snapshots"] = [
                {**snap, "resource": spelled[snap["resource"]]}
                if isinstance(snap, Mapping) and snap.get("resource") in spelled
                else snap
                for snap in snapshots
            ]
        return result

    # ─── client-dispatched actions ───────────────────────────────────────

    async def _dispatch_action(self, connection: Connection, params: Mapping[str, Any]) -> None:
        channel = params.get("channel")
        action = params.get("action")
        if not isinstance(channel, str) or not isinstance(action, Mapping):
            return
        channel = canonical_channel(channel)
        if not self.sequencer.has_channel(channel):
            # Unknown channel: silently ignore, no echo. Specified asymmetry.
            return

        # `dispatchAction` carries only {channel, clientSeq, action} -- no
        # clientId -- so the host stamps origin from the connection. Getting
        # this wrong silently breaks optimistic reconciliation for every client
        # except the originator.
        client_seq = params.get("clientSeq")
        origin = {
            "clientId": connection.client_id,
            "clientSeq": client_seq if isinstance(client_seq, int) else 0,
        }

        rejection = self._validate_client_action(connection, channel, action)
        retracted = False
        if rejection == _ALREADY_DELIVERED:
            # Everything else (policy, viewer, owner, kind) has passed: only the
            # "already delivered" refusal is open to an agent that can take the
            # message back.
            rejection = await self._retract_steered(channel, action, rejection)
            retracted = rejection is None
        if rejection is not None:
            self._audit(
                "action.rejected",
                connection,
                channel=channel,
                allowed=False,
                reason=rejection,
                detail={"action": action.get("type")},
            )
            await self._publish_dispatched(connection, channel, action, origin, rejection)
            return
        if retracted:
            await self._publish_dispatched(connection, channel, action, origin)
            return
        message = action.get("message")
        if action.get("type") in _MESSAGE_ACTIONS and isinstance(message, Mapping):
            # Pinned in the ACCEPTED action: the echo every client reconciles
            # its optimistic copy against carries the bound, so the transcript
            # records which turns the attachment stood for.
            pinned = self._pin_chat_attachments(message)
            if pinned is not message:
                action = {**action, "message": pinned}
        answer_meta: dict[str, Any] | None = None
        if action.get("type") in _TOOL_CALL_META_ACTIONS and "_meta" in action:
            action, answer_meta = self._screened_confirmation(channel, action)
        if (
            self._draining
            and action.get("type") == "chat/turnStarted"
            and self.sequencer.reducer_of(channel) == "chat"
        ):
            await self._queue_instead_of_starting(channel, action, origin)
            return
        if action.get("type") in _TOOL_RESOLVING_ACTIONS:
            # Who approved a tool call is the single event an operator is most
            # likely to be asked about, and the protocol's own validation table
            # conditions approval on the call's STATUS, never on identity.
            self._audit(
                "toolcall.resolved",
                connection,
                channel=channel,
                detail={
                    "action": action.get("type"),
                    "toolCallId": action.get("toolCallId"),
                    "approved": action.get("approved"),
                },
            )

        needed = self._captures_needed(channel, action)
        if needed:
            # Capturing asks THIS client for the plugin over `resource*`, and
            # its answers arrive through the read loop this handler is running
            # in -- awaiting them here would deadlock it. So the action waits
            # on its own task, and is published (or rejected) from there.
            self._spawn(self._capture_then_apply(connection, channel, action, origin, needed))
            return

        if action.get("type") == "search/queryChanged":
            # The search's generation moves before the action is applied, then
            # the search restarts (`Searches.change_query`).
            await self._searches.change_query(
                channel, lambda: self._publish_dispatched(connection, channel, action, origin)
            )
            return
        if action.get("type") == "chat/turnCancelled" and await self._stop_in_place(
            channel, action
        ):
            await self._publish_dispatched(
                connection,
                channel,
                action,
                origin,
                TURN_STOPPING,
            )
            return
        if action.get("type") == "chat/turnCancelled":
            # The reducer ends the turn the moment it applies this, and a reasoning
            # run still open would be left without its duration.
            await self._finish_reasoning(channel)
        await self._publish_dispatched(connection, channel, action, origin)
        await self._react(channel, action, connection, answer_meta=answer_meta)
        session = self._session_for(channel)
        if session is not None:
            if action.get("type") == "chat/isReadChanged" and action.get("isRead") is True:
                await self._roll_up_read(session)
            await self._mirror_summary(session)

    def _screened_confirmation(
        self, channel: str, action: Mapping[str, Any]
    ) -> tuple[Mapping[str, Any], dict[str, Any] | None]:
        """A client's tool-call action with its `_meta` made safe to sequence.

        Every action of `_TOOL_CALL_META_ACTIONS` (`chat/toolCallConfirmed`, `...Complete`,
        `...ResultConfirmed`, `...ContentChanged`) goes through here.

        The reducer replaces a call's `_meta` with the action's, and the result is state every
        subscriber sees and every replay carries. So the action is rewritten before it is
        published: the reserved keys (`RESERVED_META_PREFIXES`) are dropped from the client's
        keys, and the call's own `_meta` (the agent's request keys, say) is kept and wins a clash,
        so a client can neither hide nor fake what renderers read. Returns the action and the
        client's screened keys alone, which are what the provider is given.
        """
        raw = action.get("_meta")
        kept = (
            {k: v for k, v in raw.items() if isinstance(k, str) and not is_reserved_meta_key(k)}
            if isinstance(raw, Mapping)
            else {}
        )
        existing: Mapping[str, Any] = {}
        state = self.sequencer.state_of(channel)
        active = state.get("activeTurn") if isinstance(state, Mapping) else None
        for part in (active.get("responseParts") or []) if isinstance(active, Mapping) else []:
            call = part.get("toolCall") if isinstance(part, Mapping) else None
            if isinstance(call, Mapping) and call.get("toolCallId") == action.get("toolCallId"):
                found_meta = call.get("_meta")
                existing = found_meta if isinstance(found_meta, Mapping) else {}
        rewritten = {k: v for k, v in action.items() if k != "_meta"}
        merged = {**kept, **existing}
        if merged:
            rewritten["_meta"] = merged
        return rewritten, kept or None

    async def _publish_dispatched(
        self,
        connection: Connection,
        channel: str,
        action: Mapping[str, Any],
        origin: Mapping[str, Any],
        rejection_reason: str | None = None,
    ) -> None:
        """Publish a peer's action, with the sender known to the catalogue view.

        The automation catalogue delivers an origin echo by who sent it, not by
        `origin.clientId` alone (`_AutomationCatalogue._sent_by`).
        """
        token = _DISPATCHER.set(connection)
        try:
            envelope = await self.sequencer.publish(
                channel, action, origin=origin, rejection_reason=rejection_reason
            )
        finally:
            _DISPATCHER.reset(token)
        if channel == AUTOMATIONS_URI:
            self._catalogue.originated(envelope, connection)

    async def _queue_instead_of_starting(
        self, channel: str, action: Mapping[str, Any], origin: Mapping[str, Any]
    ) -> None:
        """A client started a turn while the host drains: queue it, loudly.

        Refusing with an error would throw away what the user typed at the one
        moment they cannot know a restart is under way. Instead the client's
        optimistic `chat/turnStarted` is rejected -- so it reverts the turn it
        predicted -- and the host itself sets the same message as a `queued`
        pending message, which every client renders as a chip. It runs after
        the restart: `_drain_queue` holds while draining, and the queue is part
        of what the chat persists.
        """
        await self.sequencer.publish(
            channel,
            action,
            origin=origin,
            rejection_reason="the host is restarting; your message is queued until it is back",
        )
        message = action.get("message")
        if not isinstance(message, Mapping):
            return
        await self.sequencer.publish(
            channel,
            {
                "type": "chat/pendingMessageSet",
                "kind": _PENDING_QUEUED,
                "id": f"queued-{uuid.uuid4()}",
                "message": dict(message),
            },
        )
        # The normal dispatch path persists only when the session SUMMARY moved,
        # and a pending message moves nothing the summary projects -- so without
        # this the queue exists only in memory, and the one promise made to the
        # user ("it will run once it is back") dies with the process that made it.
        session = self._session_for(channel)
        if session is not None:
            await self._mirror_summary(session)
            await self._persist(session)

    def _captures_needed(self, channel: str, action: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        """The template plugins an automation action names that have no copy yet.

        "Entries whose `id`, `uri`, and `nonce` are unchanged keep their
        existing copy, so any client can re-submit a template it received
        without being able to serve the plugin itself."
        """
        if channel != AUTOMATIONS_URI:
            return []
        action_type = action.get("type")
        if action_type == "automation/createRequested":
            definition = action.get("definition")
            return template_customizations(definition) if isinstance(definition, Mapping) else []
        if action_type != "automation/updateRequested":
            return []
        changes = action.get("changes")
        if not isinstance(changes, Mapping) or "session" not in changes:
            return []
        record = self._automations.get(str(action.get("resource")))
        existing = record.captures if record is not None else {}
        return [
            entry
            for entry in template_customizations({"session": changes["session"]})
            if not (entry.get("id") in existing and existing[str(entry["id"])].matches(entry))
        ]

    async def _capture_then_apply(
        self,
        connection: Connection,
        channel: str,
        action: Mapping[str, Any],
        origin: Mapping[str, Any],
        needed: Sequence[Mapping[str, Any]],
    ) -> None:
        """Capture every plugin *needed*, then apply the action -- or reject it whole."""
        copies: dict[str, PluginCopy] = {}
        async with self._capture_lock:
            try:
                for entry in needed:
                    copy_ = await capture_plugin(
                        entry,
                        lambda uri: self.list_client_resource(connection, uri),
                        lambda uri: self.read_client_resource(connection, uri),
                    )
                    copies[copy_.plugin_id] = copy_
            except CaptureError as exc:
                await self._publish_dispatched(
                    connection, channel, action, origin, f"capture failed: {exc}"
                )
                return
            await self._publish_dispatched(connection, channel, action, origin)
            await self._react(channel, action, connection, copies)

    def _validate_client_action(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Return a rejection reason, or ``None`` to accept.

        Invalid client actions MUST be echoed back with `rejectionReason` so the
        client can revert its optimistic prediction -- dropping them silently
        leaves that prediction applied forever.
        """
        action_type = action.get("type")
        if not isinstance(action_type, str):
            return "action has no type"
        # Protocol invariant, checked unconditionally and before any policy:
        # a client may only originate actions marked client-dispatchable.
        if not IS_CLIENT_DISPATCHABLE.get(action_type, False):
            return f"{action_type} is not client-dispatchable"
        if not self.policy.may_dispatch(connection.info, channel, action):
            return REJECTED_BY_POLICY
        if action_type in _ACTIVE_CLIENT_ACTIONS and not self._may_touch_active_client(
            connection, channel, action
        ):
            return REJECTED_BY_POLICY

        if action_type.startswith(("automation/", "automationRun/")):
            return self._validate_automation_action(connection, channel, action)

        # 1.2.0 (unreleased) features this host does not have. The generated
        # table lets a client dispatch them, so without this they would be
        # echoed as accepted and then do nothing. For a registration the spec
        # requires it: "Server MUST reject the action" when the agent does not
        # advertise `modelSourceRegistration`, and none here does.
        if action_type in _MODEL_SOURCE_ACTIONS:
            return "this host does not support model source registration"
        if action_type.startswith("search/"):
            return self._searches.dispatch_rejection(
                self._search_owner(connection), channel, action
            )

        # Shape before meaning: a tool-call action missing a REQUIRED field is
        # sequenced and fanned out, then applied by no reducer -- while the host
        # resolves the parked request by `toolCallId` and runs the tool anyway.
        # Every client ends up with a call that state says was never answered.
        malformed = tool_call_dispatch_rejection(action)
        if malformed is not None:
            return malformed

        if self.sequencer.reducer_of(channel) == "terminal":
            state = self.sequencer.state_of(channel)
            claim = claim_from_wire(state.get("claim") if isinstance(state, Mapping) else None)
            return terminal_dispatch_rejection(
                action,
                claim=claim,
                client_id=connection.client_id,
                gated=self._claim_gated,
            )

        if action_type == "root/configChanged":
            return self._validate_root_config(connection, action)

        if action_type == "changeset/filesReviewChanged":
            return self._validate_review(channel)

        if action_type == "chat/truncated":
            return self._validate_truncate(channel)

        if action_type == "session/configChanged":
            return self._validate_session_config(connection, channel, action)

        if action_type == "chat/configChanged":
            return self._validate_chat_config(connection, channel, action)

        if action_type == "session/titleChanged" and not isinstance(action.get("title"), str):
            # `SessionTitleChangedAction` declares `"required": ["type",
            # "title"]` with `"title": {"type": "string"}`
            # (actions.schema.json), and the reducer is `assign(state, "title",
            # get(action, "title"))` -- so an omitted title DELETES the key and
            # `null`/`7` are written straight through. Either way `SessionState`
            # and every `SessionSummary` projected from it lose a field their
            # own schemas require, and the cached catalogue keeps the old title
            # because `changes` has no way to say a field is gone. Rejected at
            # the boundary instead, which is also what tells the renaming
            # client its optimistic rename did not take.
            return "session/titleChanged requires a string title"

        if action_type in _WORKING_DIRECTORY_ACTIONS:
            return self._validate_working_directory_action(connection, channel, action)

        if action_type in _CHAT_WORKING_DIRECTORY_ACTIONS:
            return self._validate_chat_working_directory_action(channel, action)

        if action_type == "session/customizationToggled":
            return _enablement_rejection(action.get("enablement"))

        if action_type == "session/mcpServerBackgroundRequested":
            # The reducer no-ops unless the server is `starting` with
            # `blocking: true`; refusing that case here tells the client
            # rather than leaving it to wonder why nothing happened -- and lets
            # `_react` assume the request really did clear `blocking`.
            server = _mcp_server_state(self.sequencer.state_of(channel), action.get("id"))
            if (
                server is None
                or server.get("kind") != "starting"
                or server.get("blocking") is not True
            ):
                return "that MCP server is not blocking message processing"

        # Asked of the bound reducer, never of the URI's scheme (invariant 15).
        # Classifying by scheme happens to work for chat URIs this host mints and
        # breaks the moment a client names one, which `createChat` will allow.
        state = self.sequencer.state_of(channel)
        if self.sequencer.reducer_of(channel) == "chat" and isinstance(state, Mapping):
            if action_type == "chat/turnCancelled":
                # The id has to MATCH, not merely exist. `_end_turn` no-ops
                # unless `turnId` names the active turn, while `_react` kills
                # the running task unconditionally -- so an ordinary late
                # cancel, or the omitted-`turnId` cancel the Python client
                # sends, aborted the in-flight turn and left the host's own
                # state saying it was still running. Permanently: every later
                # `chat/turnStarted` is then rejected as "a turn is already
                # active", and no action can clear an `activeTurn` whose id
                # nothing knows. `turnId` is required by the schema.
                active = state.get("activeTurn")
                active_id = active.get("id") if isinstance(active, Mapping) else None
                if active_id is None:
                    return "no active turn to cancel"
                if not js.strict_equal(active_id, action.get("turnId")):
                    return "turnId does not name the active turn"
            worker_refused = self._worker_chat_rejection(channel, state, action)
            if worker_refused is not None:
                return worker_refused
            if action_type == "chat/turnStarted" and state.get("activeTurn") is not None:
                return "a turn is already active"
            if action_type in ("chat/pendingMessageSet", "chat/pendingMessageRemoved"):
                refused = self._pending_rejection(channel, state, action)
                if refused is not None:
                    return refused
            if action_type in _MESSAGE_ACTIONS:
                refused = self._chat_attachment_rejection(connection, action.get("message"))
                if refused is not None:
                    return refused
            if action_type == "chat/turnResume":
                return self._resume_rejection(channel, state, action)
            if (
                action_type in _TOOL_RESOLVING_ACTIONS
                and self.pending.id_for_key(action.get("toolCallId"), channel=channel) is None
            ):
                # A tool call the host is not waiting on. Rejected rather than
                # ignored, so the client reverts its optimistic state instead of
                # rendering a call as answered forever.
                return "no tool call awaiting that id"
            if action_type in _TOOL_RESOLVING_ACTIONS:
                mismatch = self._tool_park_rejection(connection, channel, action)
                if mismatch is not None:
                    return mismatch
            if action_type == "chat/toolCallConfirmed" and "selectedOptionId" in action:
                refused = _selected_option_rejection(state, action)
                if refused is not None:
                    return refused
            if action_type in _INPUT_ACTIONS and not self.pending.is_open(
                action.get("requestId"), channel=channel
            ):
                # "Servers SHOULD reject client-dispatched input actions when no
                # unresolved input-request part has the matching requestId."
                # The reducers deliberately do not check this -- upstream states
                # the rule in prose and leaves it to the host -- and without it a
                # peer can answer a request that was never asked, or answer one
                # twice and resolve a future the second time round.
                #
                # `channel=` because "no unresolved part" is PER-CHANNEL: the
                # reducer searches only the dispatched channel's active turn,
                # and ids are minted globally. Without it, answering chat A's
                # question by dispatching to chat B resolved A's future while
                # reading the answers out of B's state -- so the answers went
                # nowhere, A's transcript still said unanswered, and A stayed
                # pinned in `InputNeeded` until the session was disposed.
                return "no open input request with that id"
        return None

    async def _react(
        self,
        channel: str,
        action: Mapping[str, Any],
        connection: Connection | None = None,
        copies: Mapping[str, PluginCopy] | None = None,
        answer_meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Side effects a client action triggers on the agent.

        *answer_meta* is a confirming client's screened `_meta`: the action's own is already
        merged with the call's.

        *copies* are the plugins captured for an automation action.
        """
        action_type = action.get("type")
        if isinstance(action_type, str) and action_type.startswith(
            ("automation/", "automationRun/")
        ):
            await self._react_to_automation(channel, action, connection, copies)
            return
        if action_type == "session/customizationToggled":
            await self._react_to_toggle(channel, action)
            return
        if action_type == "session/configChanged":
            await self._react_to_config(channel, action)
            return
        if action_type == "session/isArchivedChanged":
            await self._react_to_archive(channel, action)
            return
        if action_type in _WORKING_DIRECTORY_ACTIONS:
            await self._react_to_working_directories(channel, action)
            return
        if action_type in _CHAT_WORKING_DIRECTORY_ACTIONS:
            await self._react_to_chat_working_directories(channel)
            return
        if action_type == "chat/configChanged":
            await self._react_to_chat_config(channel)
            return
        if action_type in _MCP_LIFECYCLE_ACTIONS:
            await self._react_to_mcp(channel, action)
            return
        if action_type == "session/mcpServerBackgroundRequested":
            await self._react_to_mcp_background(channel, action)
            return
        if action_type in _ACTIVE_CLIENT_ACTIONS and connection is not None:
            await self._react_to_active_client(connection, channel, action)
            return
        if action_type in ("terminal/input", "terminal/resized"):
            # Before the session lookup: a terminal channel belongs to no
            # session's chat set, so anything after that lookup is unreachable
            # for it.
            await self._forward_to_terminal(channel, action)
            return
        if action_type in _CATALOGUE_TERMINAL_ACTIONS and channel in self._live_terminals:
            # `TerminalInfo` carries `title` and `claim`, and both of these
            # actions change one of them -- but the catalogue was republished
            # only on create/exit/dispose, so `RootState.terminals` reported the
            # OLD owner. That is the field a client reads to decide whether to
            # offer an input box, so a handed-over terminal stayed typeable in
            # the wrong window and unusable in the right one.
            #
            # Membership-checked because both actions are client-dispatchable at
            # any channel: aimed at a chat, they no-op in its reducer and must
            # not drag the root channel along with them.
            await self._publish_terminal_catalogue()
            return
        session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
        if session is None:
            return
        if action_type == "chat/turnStarted":
            await self._start_turn(
                session, channel, action, principal=self._principal_of(connection)
            )
        elif action_type == "chat/turnResume":
            # Validation established the preconditions and the reducer has
            # reopened the turn; the agent picks it up under the same id.
            await self._start_turn(session, channel, action, resume=True)
        elif action_type == "chat/pendingMessageSet":
            await self._drain_queue(session, channel)
        elif action_type == "chat/pendingMessageRemoved":
            # "If its queued message is withdrawn without a turn starting from
            # it, the run is `cancelled`."
            identifier = action.get("id")
            withdrawn = self._deliveries.get(identifier) if isinstance(identifier, str) else None
            if withdrawn is not None and withdrawn.chat_uri == channel:
                withdrawn.settle("cancelled")
        elif action_type == "chat/truncated":
            await self._react_to_truncate(session, channel, action)
        elif action_type == "chat/turnCancelled":
            await self._cancel_turn(session, channel, "client cancelled")
        elif action_type == "chat/inputCompleted":
            # Resolved AFTER the reducer has applied the action (ADR 0005), so
            # the provider and the state every client can see never disagree
            # about whether the request was answered.
            request_id = action.get("requestId")
            if isinstance(request_id, str):
                response = action.get("response")
                resolved = self.pending.resolve(
                    request_id,
                    RequestOutcome(
                        response=response if isinstance(response, str) else "cancel",
                        # Read back out of state rather than off the action. The
                        # reducer has already overlaid the action's `answers`
                        # onto the drafts clients synchronised while the request
                        # was open -- "a user can answer one question on client A
                        # and another on client B" -- so the part now holds the
                        # merged result and re-deriving it here could only get it
                        # wrong.
                        payload=_answers_of(self.sequencer.state_of(channel), request_id),
                        answered_by=self._principal_of(connection),
                    ),
                )
                if resolved:
                    await self._retract_input_needed(session, request_id)
        elif action_type in _TOOL_RESOLVING_ACTIONS:
            # Scoped to the channel, like every other park lookup. Validation
            # has already refused a kind mismatch and a foreign owner, so
            # reaching here means this peer may answer this park in this way.
            request_id = self.pending.id_for_key(action.get("toolCallId"), channel=channel)
            if request_id is not None:
                if action_type == "chat/toolCallConfirmed":
                    approved = action.get("approved")
                    # `editedToolInput` is the client's rewrite of the
                    # parameters, carried so the provider runs what was
                    # approved rather than what it proposed. The rest is why:
                    # the option picked, and for a denial its reason, the
                    # user's explanation and what they suggested instead --
                    # all dropped here once, so an agent told "no, edit the
                    # other file" only ever heard "no".
                    payload = {
                        key: action[key]
                        for key in (
                            "selectedOptionId",
                            "reason",
                            "reasonMessage",
                            "userSuggestion",
                        )
                        if key in action
                    }
                    if "editedToolInput" in action:
                        payload["toolInput"] = action["editedToolInput"]
                    if answer_meta:
                        payload["_meta"] = dict(answer_meta)
                    outcome = RequestOutcome(
                        response="accept" if approved is not False else "decline",
                        payload=payload,
                        answered_by=self._principal_of(connection),
                    )
                else:
                    # A client-run tool reports success on the RESULT, and
                    # `ChatToolCallDeniedAction` says the owner "MUST dispatch
                    # this if it does not recognize the tool or cannot execute
                    # it". Reading every completion as an accept turned that
                    # refusal into a tool that ran and returned nothing, which
                    # the agent then reported as a result.
                    result = action.get("result")
                    failed = isinstance(result, Mapping) and result.get("success") is False
                    outcome = RequestOutcome(
                        response="decline" if failed else "accept",
                        payload=result,
                        answered_by=self._principal_of(connection),
                    )
                if self.pending.resolve(request_id, outcome):
                    await self._retract_input_needed(session, request_id)

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        """Run something to completion outside the caller's cancellation scope.

        A bare `create_task` can be garbage-collected mid-flight, so the
        reference is held until it finishes.
        """
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _retract_input_needed(self, session: _Session, request_id: str) -> None:
        await self.sequencer.publish(
            session.uri, {"type": "session/inputNeededRemoved", "id": request_id}
        )
        await self._mirror_summary(session)

    async def _retract_all(self, session: _Session, request_ids: Sequence[str]) -> None:
        for request_id in request_ids:
            with contextlib.suppress(Exception):
                await self._retract_input_needed(session, request_id)

    async def _forward_to_terminal(self, channel: str, action: Mapping[str, Any]) -> None:
        """Keystrokes and resizes go to the process, not into `content`.

        Echoing input into the buffer here would double it against the
        `terminal/data` the pty sends back -- which is exactly why the reducer
        treats `terminal/input` as a no-op.
        """
        terminal = self._live_terminals.get(channel)
        if terminal is None or terminal.process is None:
            return
        with contextlib.suppress(Exception):
            if action.get("type") == "terminal/input":
                data = action.get("data")
                if isinstance(data, str):
                    await terminal.process.write(data.encode())
            else:
                cols, rows = action.get("cols"), action.get("rows")
                if isinstance(cols, int) and isinstance(rows, int):
                    await terminal.process.resize(cols, rows)

    def _may_touch_active_client(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> bool:
        """A non-owner may change only an active-client entry its own principal published.

        The policy already pins a non-owner to its own connection's `clientId`,
        but that is asserted by the client and not unique, so a second
        connection claiming another's id would pass it.
        """
        session = self._sessions.get(channel)
        if session is None or self._may_manage(connection, channel):
            return True
        entry = action.get("activeClient")
        client_id = action.get("clientId")
        if action.get("type") == "session/activeClientSet":
            client_id = entry.get("clientId") if isinstance(entry, Mapping) else None
        state = self.sequencer.state_of(channel)
        clients = state.get("activeClients") if isinstance(state, Mapping) else None
        exists = any(
            isinstance(c, Mapping) and c.get("clientId") == client_id for c in clients or ()
        )
        if not exists:
            return action.get("type") == "session/activeClientSet"
        principal = self._principal_of(connection)
        return (
            principal is not None
            and isinstance(client_id, str)
            and session.active_publishers.get(client_id) == principal
        )

    async def _react_to_active_client(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> None:
        """Expand any plugins the client just published.

        Done here rather than at `createSession` because a client re-publishes
        as its workspace changes -- "this is also how a client updates its
        published tools or customizations: re-dispatch with the full, updated
        entry" -- and `nonce` exists precisely so a host can tell one
        publication from the next.

        Expansion runs detached: it makes requests back to the client, and
        awaiting them inline would block this connection's notification handler
        on a response that can only arrive through the same read loop.
        """
        if channel not in self._sessions:
            return
        if action.get("type") == "session/activeClientRemoved":
            self._sessions[channel].active_publishers.pop(str(action.get("clientId")), None)
        else:
            published_by = action.get("activeClient")
            if isinstance(published_by, Mapping) and isinstance(published_by.get("clientId"), str):
                self._sessions[channel].active_publishers[published_by["clientId"]] = (
                    self._principal_of(connection)
                )
        await self._tell_active_clients(self._sessions[channel])
        if action.get("type") == "session/activeClientRemoved":
            # The same SHOULD as on disconnect: a client that leaves the session
            # is as unable to answer as one whose socket dropped.
            removed = action.get("clientId")
            if isinstance(removed, str):
                await self._fail_client_tools(
                    self._sessions[channel], removed, "the client left the session"
                )
            return
        entry = action.get("activeClient")
        published = entry.get("customizations") if isinstance(entry, Mapping) else None
        for plugin in published if isinstance(published, list) else ():
            if not isinstance(plugin, Mapping) or plugin.get("type") != "plugin":
                continue
            if self._already_expanded(channel, plugin):
                continue
            self._spawn(self._expand_quietly(connection, channel, plugin))

    def _already_expanded(self, session_uri: str, plugin: Mapping[str, Any]) -> bool:
        """Whether this exact publication has been expanded before.

        `nonce` is "an opaque version token used by the host to detect changes",
        so a republication with an unchanged nonce is the same plugin and
        re-reading every child of it would be a round trip per file for nothing.
        """
        session = self._sessions.get(session_uri)
        if session is None:
            return False
        identity = (plugin.get("id"), plugin.get("nonce"))
        if identity in session.expanded_plugins:
            return True
        session.expanded_plugins.add(identity)
        return False

    async def _expand_quietly(
        self, connection: Connection, session_uri: str, plugin: Mapping[str, Any]
    ) -> None:
        """A client that cannot serve its own plugin is not an error here.

        It published something it could not back up, which is its problem; the
        session carries on without those children rather than failing anything.
        """
        try:
            await self.expand_client_plugin(connection, session_uri, plugin)
        except Exception:
            _log.debug("could not expand client plugin %s", plugin.get("id"))

    async def _react_to_mcp(self, channel: str, action: Mapping[str, Any]) -> None:
        """Route a client's start/stop request to whoever owns the runtime.

        The reducer already moves the customization to `starting`/`stopped`, so
        every client agrees on the intent without this. What it cannot do is
        make the server actually start -- the provider owns the process, and
        this host spawns nothing (see `ManagesMcpServers`).
        """
        session = self._sessions.get(channel)
        if session is None or not isinstance(session.agent_session, ManagesMcpServers):
            return
        customization_id = action.get("id")
        if not isinstance(customization_id, str):
            return
        starting = action.get("type") == "session/mcpServerStartRequested"
        with contextlib.suppress(Exception):
            if starting:
                await session.agent_session.start_mcp_server(customization_id)
            else:
                await session.agent_session.stop_mcp_server(customization_id)

    async def _react_to_mcp_background(self, channel: str, action: Mapping[str, Any]) -> None:
        """Ask the provider to stop blocking on a starting server (1.0.0).

        The reducer has already set `blocking: false` optimistically. If the
        provider cannot background the startup -- or has no way to -- the host
        stays authoritative the way the spec describes: it republishes the
        `starting` state with `blocking: true`.
        """
        session = self._sessions.get(channel)
        customization_id = action.get("id")
        if session is None or not isinstance(customization_id, str):
            return
        agreed = False
        if isinstance(session.agent_session, BackgroundsMcpServers):
            with contextlib.suppress(Exception):
                agreed = bool(await session.agent_session.background_mcp_server(customization_id))
        if agreed:
            return
        entry = _mcp_server_entry(self.sequencer.state_of(channel), customization_id)
        if entry is None or (entry.get("state") or {}).get("kind") != "starting":
            # It finished starting (or stopped) in the meantime; there is no
            # longer anything to block on, so nothing to reassert.
            return
        reassert: dict[str, Any] = {
            "type": "session/mcpServerStateChanged",
            "id": customization_id,
            "state": {**entry["state"], "blocking": True},
        }
        # `channel` is written unconditionally by the reducer, so omitting it
        # would detach the server's MCP channel.
        if "channel" in entry:
            reassert["channel"] = entry["channel"]
        await self.sequencer.publish(channel, reassert)

    async def _react_to_toggle(self, channel: str, action: Mapping[str, Any]) -> None:
        """Tell the provider a customization was switched on or off.

        The reducer has already applied the decisions in state, so clients
        agree without this. What they cannot do is stop the *agent* using a
        disabled skill -- only the provider can, and only if it is told. The
        provider hears the *effective* value, which the spec defines as the
        most specific decision: ``enablement?.[0]?.enabled ?? true``.
        """
        session = self._sessions.get(channel)
        if session is None or not isinstance(session.agent_session, HandlesCustomizations):
            return
        customization_id = action.get("id")
        if not isinstance(customization_id, str):
            return
        with contextlib.suppress(Exception):
            await session.agent_session.customization_toggled(
                customization_id, _effective_enabled(action.get("enablement"))
            )

    def _terminal_command(self, action: Mapping[str, Any]) -> str | None:
        """The command a `!`-prefixed message asks for, if this host runs them.

        "Prefix that the host recognizes at the start of a user `Message.text`
        as a shorthand for executing the remainder as a terminal command."
        Advertised in `initialize` behind a real backend -- and until now
        advertised and not implemented, which is worse than absent: the input
        box promises a shortcut that silently goes to the agent instead.
        """
        if TERMINAL_COMMAND_PREFIX not in self._advertised_prefix():
            return None
        message = action.get("message")
        text = message.get("text") if isinstance(message, Mapping) else None
        if not isinstance(text, str) or not text.startswith(TERMINAL_COMMAND_PREFIX):
            return None
        command = text[len(TERMINAL_COMMAND_PREFIX) :].strip()
        return command or None

    def _advertised_prefix(self) -> str:
        """`!` when a backend is installed **and actually runs commands**.

        Read from the same condition `initialize` publishes, so the two cannot
        say different things.

        The class check alone was not enough. A host may install a backend that
        deliberately executes nothing — to satisfy a client that opens a terminal
        unconditionally, and explain itself in the panel instead of refusing and
        producing an error toast on every focus. Such a backend must NOT advertise
        `!`, for exactly the reason the refusing default does not: it would turn a
        working input into a dead end.

        Feature-detected via `runs_commands`, defaulting True, so every existing
        backend is unaffected and only one that opts out is treated as inert.
        """
        if self.terminals.__class__ is RefusingTerminalBackend:
            return ""
        if getattr(self.terminals, "runs_commands", True) is False:
            return ""
        return TERMINAL_COMMAND_PREFIX

    async def _run_terminal_command(
        self, session: _Session, channel: str, action: Mapping[str, Any], command: str
    ) -> None:
        """Execute a `!command` and report it as a tool call on the chat.

        A tool call rather than a bare text part, for two reasons: it is what
        the thing IS -- something ran, with an input and an output -- and it is
        the shape that carries `_meta.ptyTerminal`, which is what makes a client
        render a terminal instead of a paragraph of escape sequences.

        The terminal is created and disposed here rather than being left on the
        session. `!ls` is a one-shot; a peer that wants a terminal it can type
        into calls `createTerminal`.
        """
        turn_id = action.get("turnId")
        if not isinstance(turn_id, str):
            return
        sink = ActionTurnSink(
            self.sequencer,
            channel,
            turn_id,
            self.pending,
            session.uri,
            lambda: self._mirror_summary(session),
            self._advertise_resource,
        )
        call_id = f"terminal-{uuid.uuid4()}"
        started = time.monotonic()
        await sink.tool_call_started(
            call_id,
            "terminal",
            {"command": command},
            display_name=command,
            intention=f"Run {command!r}",
        )

        # A session claim, tied to the turn and the call that produced it: this
        # terminal belongs to the command, not to a client, so it dies with the
        # session rather than with whoever happened to type the `!`.
        claim = TerminalSessionClaim(session.uri, channel, turn_id, call_id)
        chunks: list[bytes] = []
        terminal_uri = f"ahp-terminal:/{uuid.uuid4()}"
        request = TerminalRequest(
            channel=terminal_uri,
            claim=claim,
            name=command,
            # The session's own first working directory, so `!ls` lists what the
            # user is looking at rather than wherever the host happens to run.
            cwd=_first_working_directory(self.sequencer.state_of(session.uri)),
            command=["/bin/sh", "-c", command],
        )
        try:
            process = await self.terminals.create(request, chunks.append)
        except Exception as exc:
            await sink.tool_call_completed(
                call_id,
                {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}]},
                success=False,
                past_tense_message=f"Could not run {command!r}",
            )
            await self._settle_turn(session, channel, turn_id, started)
            return

        self._oneshot_terminals[terminal_uri] = process
        try:
            code = await process.wait()
        finally:
            # Reached on CANCELLATION, which is the whole point. A client's
            # `chat/turnCancelled` cancels this task while it is parked on
            # `wait()`, and the kill used to be on the line *after* that await:
            # a cancelled `!sleep 400` left the shell -- and every process in
            # its group -- running, invisible to `aclose()` because a one-shot
            # has no `_Terminal` and no entry in `_live_terminals`. Measured:
            # the child outlived the host process and reparented to init.
            #
            # `kill()` is the same SIGHUP -> SIGTERM -> SIGKILL escalation an
            # ordinary terminal gets, awaited here rather than spawned: a task
            # started during cancellation is not guaranteed to run before the
            # loop stops.
            with contextlib.suppress(Exception):
                await process.kill()
            # After the kill, deliberately. If the kill is itself interrupted --
            # a second cancel, a loop shutting down -- the entry stays in the
            # registry and `aclose` gets one more chance at the child.
            self._oneshot_terminals.pop(terminal_uri, None)
        # Decoded with `replace`: a command that writes invalid UTF-8 -- which
        # any binary output is -- must not take the turn down with it.
        output = b"".join(chunks).decode("utf-8", "replace")
        await sink.tool_call_completed(
            call_id,
            {"content": [{"type": "text", "text": output}]},
            success=code == 0,
            past_tense_message=f"Ran {command!r}" + ("" if code == 0 else f" (exit {code})"),
        )
        await self._settle_turn(session, channel, turn_id, started)

    async def _settle_turn(
        self, session: _Session, channel: str, turn_id: str, started: float
    ) -> None:
        """Complete a turn the host ran itself, and do the turn-end chores."""
        await self.sequencer.publish(
            channel,
            {
                "type": "chat/turnComplete",
                "turnId": turn_id,
                "duration": max(0, int((time.monotonic() - started) * 1000)),
            },
        )
        self._spawn(self._mark_unread(session))
        self._spawn(self._drain_queue(session, channel))
        with contextlib.suppress(Exception):
            await self._mirror_summary(session)

    async def _start_turn(
        self,
        session: _Session,
        channel: str,
        action: Mapping[str, Any],
        agent: AgentSession | None = None,
        *,
        resume: bool = False,
        principal: str | None = None,
    ) -> None:
        """Run *action* as a turn on *channel*, by *agent* if given (an external
        turn) or else the session's own agent.

        With *resume*, *action* is an accepted `chat/turnResume`: the reducer
        has reopened the failed turn, and the agent continues it
        (`ResumesTurns.resume_turn`) rather than being sent a message.
        """
        command = None if resume else self._terminal_command(action)
        if command is not None:
            # Never reaches the provider. The user asked the HOST to run a
            # command; handing it to an agent as a message beginning with `!`
            # is what the prefix exists to stop.
            task = asyncio.create_task(
                self._run_terminal_command(session, channel, action, command)
            )
        else:
            if not resume:
                await self._seed_title(session, channel, action)
            runner = TurnRunner(
                self.sequencer,
                channel,
                self.pending,
                session.uri,
                lambda: self._mirror_summary(session),
                self._advertise_resource,
                content=session.content,
                annotations_uri=session.annotations_uri,
            )
            session.runners[channel] = runner
            task = asyncio.create_task(
                self._run_turn(session, runner, action, agent, resume=resume, principal=principal)
            )
        session.turns[channel] = task
        session.turn_started[channel] = time.monotonic()
        # Both ends of the turn, from ONE place each. A changeset operation is
        # greyed while a turn is in flight, and the done callback is the only
        # hook every path passes through -- normal completion, a raise, and the
        # `task.cancel()` in `_cancel_turn`, `_react_to_truncate` and
        # `aclose()`. Hanging it off each of those instead is how the gate came
        # to be evaluated once and never again.
        task.add_done_callback(lambda _: self._spawn(self._settle_operations(session)))
        await self._sync_operation_status(session)

    async def _settle_operations(self, session: _Session) -> None:
        """`_sync_operation_status`, safe to run after the session is gone.

        Fired from a task callback, so it can land during shutdown or after a
        `disposeSession` dropped the channels underneath it -- neither of which
        is a fault worth surfacing as an unretrieved task exception.
        """
        if self._sessions.get(session.uri) is not session:
            return
        with contextlib.suppress(Exception):
            await self._sync_operation_status(session)

    async def _cancel_turn(self, session: _Session, chat: str, reason: str) -> None:
        """Stop the turn running in ONE chat.

        Cancelling the task is the real signal: the provider's
        `send_user_message` coroutine runs inside it, so it takes a
        `CancelledError` at its next await and its sink stops publishing.

        `AgentSession.cancel()` is a courtesy on top -- and it is
        SESSION-scoped, because a session has one agent session shared by every
        chat. So it is only sent when nothing else in this session is still
        running. A provider that treats it as "stop everything" (the shipped
        `EchoProvider` sets a flag the whole session reads) would otherwise
        truncate an innocent chat's answer because a different chat was
        cancelled -- which is precisely the class of bug this method exists to
        close, one layer down.

        An agent session that is `CancelsChats` is told exactly which chat
        instead -- every time that chat had a turn to cancel, whatever else is
        running -- and never gets the session-wide `cancel`.
        """
        running = session.running(chat)
        for task in running:
            task.cancel()
        session.turns.pop(chat, None)
        if chat in session.provider_chats:
            # The provider's worker turn: its callback has the CancelledError,
            # and the agent session is not this chat's to interrupt.
            return
        agent = self._agent_for(session, chat)
        if isinstance(agent, CancelsChats):
            if running:
                try:
                    await agent.cancel_chat(chat, reason)
                except Exception:
                    _log.exception("cancel_chat failed for %s", chat)
            return
        # `AgentSession.cancel()` is session-scoped: only when nothing else THIS agent
        # runs is still going (a guest's chats are not the session agent's).
        if agent is not None and not any(
            session.running(c) for c in session.chat_uris if self._agent_for(session, c) is agent
        ):
            with contextlib.suppress(Exception):
                await agent.cancel(reason)

    async def _stop_in_place(self, channel: str, action: Mapping[str, Any]) -> bool:
        """Ask an agent that `FinishesCancelledTurns` to stop, and keep the turn running.

        ``True`` when it took the request: the turn stays active, shown as
        "Stopping", and ends as `chat/turnCancelled` when the provider's turn
        returns (`TurnRunner.stopping`). ``False`` (another kind of agent, a
        worker chat, no turn running, a turn already stopping, the agent had
        nothing to stop) leaves the caller to cancel the turn at once.
        """
        session = self._session_for(channel)
        if session is None or channel in session.provider_chats:
            return False
        runner = session.runners.get(channel)
        agent = self._agent_for(session, channel)
        if (
            runner is None
            or runner.stopping
            or runner.sink is None
            or not session.running(channel)
            or not isinstance(agent, FinishesCancelledTurns)
        ):
            return False
        reason = "client cancelled"
        try:
            stopping = await agent.request_stop(channel, reason)
        except Exception:
            _log.exception("request_stop failed for %s", channel)
            return False
        if not stopping:
            return False
        runner.stopping = True
        with contextlib.suppress(Exception):
            await runner.sink.set_activity("Stopping")
        return True

    async def _finish_reasoning(self, chat: str) -> None:
        """Close the reasoning run open in *chat*'s running turn, before the turn is ended."""
        session = self._session_for(chat)
        runner = session.runners.get(chat) if session is not None else None
        if runner is not None and runner.sink is not None:
            with contextlib.suppress(Exception):
                await runner.sink.finish_reasoning()

    async def _end_stranded_turn(self, session: _Session, chat: str) -> None:
        """Publish a terminal action for a turn nothing else will ever end.

        A turn stream ends on `chat/turnComplete`, `chat/turnCancelled` or
        `chat/error`, and a dropped channel produces none of the three: a
        `disposeSession` or `disposeChat` mid-turn left every subscriber
        awaiting a turn that had already stopped. The client's own `TurnStream`
        does not time out on the protocol's behalf -- it waits, and the caller
        of `await prompt()` waits with it.

        `chat/turnCancelled` -- "Turn was aborted; server stops processing" --
        is what dispose does, said in the spec's own words. Published while the
        channel still exists and after the task is cancelled, so the reducer
        clears `activeTurn` and nothing the runner was mid-way through can land
        behind it.
        """
        state = self.sequencer.state_of(chat)
        active = state.get("activeTurn") if isinstance(state, Mapping) else None
        turn_id = active.get("id") if isinstance(active, Mapping) else None
        started = session.turn_started.pop(chat, None)
        if not isinstance(turn_id, str):
            return
        await self._finish_reasoning(chat)
        # Measured, like `_settle_turn`'s. `duration` is required on every
        # terminal action and a client renders it as the turn's elapsed time,
        # so a hardcoded zero would show every disposed turn as instantaneous.
        elapsed = 0 if started is None else max(0, int((time.monotonic() - started) * 1000))
        await self.sequencer.publish(
            chat, {"type": "chat/turnCancelled", "turnId": turn_id, "duration": elapsed}
        )

    async def _react_to_truncate(
        self, session: _Session, channel: str, action: Mapping[str, Any]
    ) -> None:
        """Make the agent forget what the client just stopped showing.

        Two halves. "If there is an active turn it is silently dropped and the
        chat status returns to `idle`" -- the reducer does the status, this does
        the actual task, which would otherwise keep publishing deltas into a
        transcript that no longer has a turn to hang them on. Then the provider
        is told, because the reducer can only rewrite state and only the
        provider owns the agent's memory.

        `_validate_truncate` has already refused this for a provider that cannot
        forget, so reaching here means one can.
        """
        # THIS chat's turn. Truncating one chat's history must not abort a turn
        # running in another.
        await self._cancel_turn(session, channel, "history truncated")
        agent = self._agent_for(session, channel)
        if not isinstance(agent, TruncatesHistory):
            return
        # Read EXACTLY as the reducer reads it. An absent key clears
        # everything; an explicit null is not the same thing -- the reducer
        # searches for a turn with that id, finds none and no-ops -- and a
        # string truncates after that turn. Collapsing null into absent here
        # would have the agent forget a whole conversation the client still
        # shows, which is the same defect as this one with the sides swapped.
        if "turnId" not in action:
            target: str | None = None
        elif isinstance(action["turnId"], str):
            target = action["turnId"]
        else:
            return
        with contextlib.suppress(Exception):
            await agent.history_truncated(channel, target)

    async def _drain_queue(self, session: _Session, channel: str) -> None:
        """Consume what the chat's pending list lets run now.

        "If the chat is idle when a queued message is set, the server SHOULD
        immediately consume it and start a new turn" -- and
        `chat/pendingMessageRemoved` is "dispatched ... by the server when it
        consumes a message". We did neither, so a follow-up typed while the
        agent worked stayed in the chip forever: the client showed it queued and
        waited for a host that was never coming back for it.

        Since 1.1.0 steering and queued input share one list, each entry with a
        `kind`. While a turn runs, every steering entry is offered to it in
        list order; while idle, steering the turn never took runs next, ahead
        of the queue -- and a queued pick skips steering entries rather than
        taking `queuedMessages[0]`, which removing as `queued` would no longer
        take off the list (the reducer matches the kind), so it would run again
        after every turn.

        Called at both ends -- when a message is queued, and when a turn
        finishes -- because "idle" is a race either way round.
        """
        state = self.sequencer.state_of(channel)
        if not isinstance(state, Mapping):
            return
        handed_off = session.handed_off.setdefault(channel, set())
        # Only string ids are tracked: an id is peer-chosen and may be an
        # object, which a Python set cannot even be asked about.
        entries = [
            (kind, entry)
            for kind, entry in _pending_entries(state)
            if not (isinstance(entry.get("id"), str) and entry.get("id") in handed_off)
        ]
        if state.get("activeTurn") is not None:
            for kind, entry in entries:
                if kind == _PENDING_STEERING and not await self._steer(session, channel, entry):
                    # Not taken. The later ones wait too, so the agent never
                    # sees steering out of the order it was typed.
                    break
            return
        if self._draining:
            # Idle, with something waiting -- and the host is on its way out.
            # Starting it now would only be cut off again; it stays in the
            # list, which the chat persists, and the next process runs it.
            return
        if channel in session.provider_chats:
            # A worker chat's turns are the agent's; a message it never took is
            # withdrawn rather than run as a turn `send_user_message` would
            # receive for a chat that only ever runs `ProviderChat.run_turn`.
            for kind, entry in entries:
                await self.sequencer.publish(
                    channel,
                    {"type": "chat/pendingMessageRemoved", "kind": kind, "id": entry.get("id")},
                )
                identifier = entry.get("id")
                withdrawn = (
                    self._deliveries.get(identifier) if isinstance(identifier, str) else None
                )
                if withdrawn is not None:
                    withdrawn.settle("failed", "the automation's chat does not take messages")
            return
        picked = next(
            (pair for pair in entries if pair[0] == _PENDING_STEERING),
            next((pair for pair in entries if pair[0] == _PENDING_QUEUED), None),
        )
        if picked is None:
            return
        kind, entry = picked
        message = entry.get("message")
        if not isinstance(message, Mapping):
            return
        identifier = entry.get("id")
        delivery = self._deliveries.get(identifier) if isinstance(identifier, str) else None
        if (
            delivery is None
            and kind == _PENDING_QUEUED
            and isinstance(identifier, str)
            and identifier in self._run_records
        ):
            # A run's message left behind by a process that stopped while it
            # waited. That run was failed on restore, so the message is
            # withdrawn, not run as a turn no run follows.
            await self.sequencer.publish(
                channel, {"type": "chat/pendingMessageRemoved", "kind": kind, "id": identifier}
            )
            await self._drain_queue(session, channel)
            return
        if isinstance(identifier, str):
            handed_off.add(identifier)
        # Removed BEFORE the turn starts, and awaited. The entry has to leave
        # the list while the chat is still idle: once `chat/turnStarted`
        # lands, a second `_drain_queue` would find the same entry, see a turn
        # already active, and leave it -- but a removal published *after* the
        # turn ended would race the next drain and run it twice.
        await self.sequencer.publish(
            channel, {"type": "chat/pendingMessageRemoved", "kind": kind, "id": identifier}
        )
        started = {
            "type": "chat/turnStarted",
            "turnId": f"queued-{uuid.uuid4()}",
            "startedAt": now_iso(),
            "message": dict(message),
        }
        # PUBLISHED, then run. A client-dispatched turn is published by the
        # dispatch path before `_react` runs it; a turn the host starts by
        # itself has no such path, and running it without publishing leaves the
        # chat with no turn at all -- the deltas arrive against a turn no client
        # has ever heard of. Not routed back through `_react`, which would run
        # it a second time.
        await self.sequencer.publish(channel, started)
        await self._start_turn(session, channel, started)
        if delivery is not None and delivery.chat_uri == channel:
            delivery.task = session.turns.get(channel)
            delivery.settle("started", started["turnId"], delivery.task)

    async def _retract_steered(
        self, channel: str, action: Mapping[str, Any], refused: str
    ) -> str | None:
        """Honour a client's removal of a steering message already handed to the agent.

        Called only for a removal that passed every other check and was refused
        as delivered (*refused*): such a message has left the pending list.
        When the agent can `unsteer` it and does, the removal stands (``None``:
        it is published as accepted, the reducer finds nothing left to remove)
        and the message is forgotten. Otherwise the reason to reject with is
        returned. The id is taken out of `steered` while the agent is asked, so
        a second removal of it cannot ask again, and put back unless the agent
        retracted it.
        """
        identifier = action.get("id")
        if (
            action.get("type") != "chat/pendingMessageRemoved"
            or action.get("kind") != _PENDING_STEERING
            or not isinstance(identifier, str)
        ):
            return refused
        session = self._session_for(channel)
        steered = session.steered.get(channel) if session is not None else None
        if session is None or steered is None or identifier not in steered:
            return refused
        agent = self._agent_for(session, channel)
        if not isinstance(agent, RetractsSteering):
            return refused
        steered.discard(identifier)
        reason = refused
        try:
            retracted = await asyncio.wait_for(
                agent.unsteer(channel, identifier), timeout=_UNSTEER_TIMEOUT
            )
        except TimeoutError:
            _log.warning("retracting a steering message on %s timed out", channel)
            retracted = False
            reason = "the agent did not answer the removal in time"
        except Exception:
            _log.exception("retracting a steering message on %s failed", channel)
            retracted = False
        if not retracted:
            steered.add(identifier)
            return reason
        withdrawn = self._deliveries.get(identifier)
        if withdrawn is not None and withdrawn.chat_uri == channel:
            withdrawn.settle("cancelled")
        return None

    async def _steer(self, session: _Session, channel: str, entry: Mapping[str, Any]) -> bool:
        """Offer one steering message to the turn running on *channel*.

        Taken, it leaves the pending list -- that entry and no other: "A later
        submission MUST NOT implicitly consume an earlier one" -- and is noted
        in the transcript. Not taken, it stays, and `_drain_queue` runs it once
        the chat is idle. Returns whether it was taken.
        """
        message = entry.get("message")
        runner = session.runners.get(channel)
        agent = self._agent_for(session, channel)
        if (
            not isinstance(message, Mapping)
            or not isinstance(agent, SteersTurns)
            or runner is None
            or runner.sink is None
            # Not into an agent running on values it was never given: the entry stays
            # pending, and `_react_to_chat_config` has ended the turn.
            or channel in session.undelivered_chats
        ):
            return False
        identifier = entry.get("id")
        handed_off = session.handed_off.setdefault(channel, set())
        # Marked before the agent is asked: an edit arriving while `steer` is
        # awaited would otherwise be accepted and then wiped by our removal.
        if isinstance(identifier, str):
            handed_off.add(identifier)
        steering = user_message(
            message,
            chat_uri=channel,
            attached=attached_chats(self.sequencer, message),
            annotations=attached_annotations(self.sequencer, message, session.annotations_uri),
        )
        text = steering.text
        try:
            if isinstance(identifier, str) and steer_takes_message_id(agent.steer):
                taken = await agent.steer(channel, steering, message_id=identifier)
            else:
                taken = await agent.steer(channel, steering)
        except Exception:
            _log.exception("steering %s failed", channel)
            taken = False
        if not taken:
            if isinstance(identifier, str):
                handed_off.discard(identifier)
            return False
        if isinstance(identifier, str) and isinstance(agent, RetractsSteering):
            session.steered.setdefault(channel, set()).add(identifier)
        await self.sequencer.publish(
            channel,
            {"type": "chat/pendingMessageRemoved", "kind": _PENDING_STEERING, "id": identifier},
        )
        await runner.sink.steered(text)
        return True

    async def _seed_title(self, session: _Session, channel: str, action: Mapping[str, Any]) -> None:
        """Name a still-unnamed session after the message that started it.

        Every session is called "New Session", so a list with three of them is
        three identical rows. The reference host writes a real title with a
        small model, which needs credentials we do not have -- but the first
        thing the user said is the same information in a rougher form, and it is
        right here.

        Only for a session nobody has named. A client can dispatch
        `session/titleChanged` to rename one, and overwriting that would make
        the rename look like it failed. The default chat only, too: a side chat
        asking "what does this do?" must not become the session's name.
        """
        if channel != session.chat_uri:
            return
        if _published_title(self.sequencer.state_of(session.uri)) != _DEFAULT_SESSION_TITLE:
            return
        message = action.get("message")
        text = message.get("text") if isinstance(message, Mapping) else None
        title = _title_from(text if isinstance(text, str) else "")
        if title is None:
            return
        await self.sequencer.publish(session.uri, {"type": "session/titleChanged", "title": title})
        await self._mirror_summary(session)

    async def _roll_up_read(self, session: _Session) -> None:
        """Mark the session read once every one of its chats is read.

        Some clients mark a chat read (`chat/isReadChanged`) and never dispatch
        `session/isReadChanged`, which would leave the session's unread dot up
        forever. The session is read exactly when no chat is unread, so the
        host publishes the session-level action itself, the same one a client
        would have sent. `_mark_unread` is the other direction.
        """
        state = self.sequencer.state_of(session.uri)
        if not isinstance(state, Mapping):
            return
        status = state.get("status")
        if not isinstance(status, int) or status & SessionStatus.IS_READ:
            return
        for chat_uri in {session.chat_uri, *session.chat_uris}:
            chat = self.sequencer.state_of(chat_uri)
            chat_status = chat.get("status") if isinstance(chat, Mapping) else None
            if not isinstance(chat_status, int) or not chat_status & SessionStatus.IS_READ:
                return
        await self.sequencer.publish(session.uri, {"type": "session/isReadChanged", "isRead": True})

    async def _mark_unread(self, session: _Session) -> None:
        """Return the unread dot after the agent has answered.

        `session/isReadChanged` is a two-party protocol: a client dispatches it
        with `true` when a human looks at the session, and the host is what
        turns it back to `false` when something new arrives. Implementing only
        the client's half means the dot appears exactly once, on a session that
        has never been opened, and never again however many times the agent
        answers.

        Not while somebody is watching. `activeClients` is the session's own
        record of which clients have it open; marking one of those unread would
        put a badge on the session currently on screen.
        """
        state = self.sequencer.state_of(session.uri)
        if not isinstance(state, Mapping):
            return
        clients = state.get("activeClients")
        if isinstance(clients, list) and clients:
            return
        status = state.get("status")
        if not isinstance(status, int) or not status & SessionStatus.IS_READ:
            return
        with contextlib.suppress(Exception):
            await self.sequencer.publish(
                session.uri, {"type": "session/isReadChanged", "isRead": False}
            )
            await self._mirror_summary(session)

    async def _resume_if_restored(self, session: _Session) -> None:
        """Give a restored session its agent back, on its first turn.

        Restored sessions start without one (see :meth:`restore`) so a host
        with many stored sessions doesn't start many agents. The provider gets
        what it persisted plus what the session's state says now: its folders
        and its config *values*, which a client may have changed since.
        Failing leaves the session without an agent, and the turn then fails
        as `provider.resumeSession` -- which is what it is.
        """
        provider = self._provider_of(session)
        if session.agent_session is not None or not isinstance(provider, ResumableAgentProvider):
            return
        state = self.sequencer.state_of(session.uri)
        state = state if isinstance(state, Mapping) else {}
        config = state.get("config")
        values = config.get("values") if isinstance(config, Mapping) else None
        folders = state.get("workingDirectories")
        context = AgentSessionContext(
            publisher=session.publisher,
            session_uri=session.uri,
            chat_uri=session.chat_uri,
            provider_id=session.provider_id,
            working_directories=tuple(f for f in folders or () if isinstance(f, str)),
            config=dict(values) if isinstance(values, Mapping) else {},
            resume_state=session.resume_state,
            principal=session.principal,
            meta=session.open_meta,
        )
        try:
            agent = await provider.resume_session(context)
        except Exception:
            _log.exception("could not resume %s", session.uri)
            return
        if session.agent_session is not None:
            # Two first turns raced to resume the same session (two chats at
            # once): the other one won. Keep its agent; this one is surplus.
            with contextlib.suppress(Exception):
                await agent.aclose()
            return
        # Its chats first: the agent must know a chat exists before anything
        # -- the turn that triggered this resume, or a client -- reaches it.
        await self._attach_agent(session, agent)
        # The context names no clients (they are not the creator), but some may
        # have joined while the session waited for its agent.
        await self._tell_active_clients(session)

    async def _react_to_config(self, channel: str, action: Mapping[str, Any]) -> None:
        """Tell the agent a `sessionMutable` property changed, then save it.

        Validation already limited the change to properties the provider
        declared mutable. A restored session with no agent yet gets nothing to
        call: the new values are in state, and resuming reads them from there.

        A `chatMutable` key is still forwarded: it is the session's own value
        and the seed for chats created from now on (`_seed_chat`), and an agent
        keeps it for chats it was never given values for. It moves no chat that
        has a config -- a chat's values change only on that chat
        (`chat/configChanged`) -- so a provider must not apply it to those.
        """
        session = self._sessions.get(channel)
        values = action.get("config")
        if session is None or not isinstance(values, Mapping):
            return
        if isinstance(session.agent_session, ReconfiguresSessions):
            try:
                await session.agent_session.config_changed(dict(values))
            except Exception:
                _log.exception("config_changed failed for %s", channel)
        await self._persist(session)

    async def _react_to_archive(self, channel: str, action: Mapping[str, Any]) -> None:
        """Tell the agent its session was archived or unarchived, then save it."""
        session = self._sessions.get(channel)
        archived = action.get("isArchived")
        if session is None or not isinstance(archived, bool):
            return
        if archived:
            await self._abandon_deliveries(session.chat_uris, "the run's session was archived")
        for agent in self._all_agents(session):
            if not isinstance(agent, ArchivesSessions):
                continue
            try:
                await agent.archived_changed(archived)
            except Exception:
                _log.exception("archived_changed failed for %s", channel)
        await self._persist(session)

    async def _react_to_working_directories(
        self, channel: str, action: Mapping[str, Any] | None = None
    ) -> None:
        """Tell the agent the session's folders changed, then save it.

        The whole set, read back from state, rather than the one action: the
        reducer is what decides the result of a set/remove/replace, and an
        agent re-deriving it would be a second reducer that could disagree.
        A restored session with no agent yet gets nothing to call: resuming
        reads its folders from state (`_resume_if_restored`).

        Then the chats: a chat's subset "MUST be present in the owning
        session's `workingDirectories`", so a folder the session just lost
        leaves every subset that named it, and a REPLACED folder is replaced
        in them too -- a chat narrowed to the old checkout follows it to the
        new one rather than silently losing all access.
        """
        session = self._sessions.get(channel)
        if session is None:
            return
        state = self.sequencer.state_of(channel)
        directories = state.get("workingDirectories") if isinstance(state, Mapping) else None
        current = [d for d in directories or () if isinstance(d, str)]
        for agent in self._all_agents(session):
            if not isinstance(agent, FollowsWorkingDirectories):
                continue
            try:
                await agent.working_directories_changed(current)
            except Exception:
                _log.exception("working_directories_changed failed for %s", channel)
        replaced = (
            (action.get("directory"), action.get("replacement"))
            if action is not None and action.get("type") == "session/workingDirectoryReplaced"
            else None
        )
        for chat in sorted(session.chat_uris):
            await self._prune_chat_directories(session, chat, current, replaced)
        await self._persist(session)

    async def _prune_chat_directories(
        self,
        session: _Session,
        chat: str,
        session_directories: Sequence[str],
        replaced: tuple[Any, Any] | None,
    ) -> None:
        """Keep one chat's subset inside the session's set, after it changed."""
        state = self.sequencer.state_of(chat)
        subset = state.get("workingDirectories") if isinstance(state, Mapping) else None
        if not isinstance(subset, list):
            # No subset: the chat follows the session's set, already told.
            return
        stale = [d for d in subset if d not in session_directories]
        if not stale:
            return
        for directory in stale:
            await self.sequencer.publish(
                chat, {"type": "chat/workingDirectoryRemoved", "directory": directory}
            )
        if replaced is not None:
            old, new = replaced
            if old in stale and isinstance(new, str) and new in session_directories:
                await self.sequencer.publish(
                    chat, {"type": "chat/workingDirectorySet", "directory": new}
                )
        await self._tell_chat_directories(session, chat)

    async def _react_to_chat_config(self, channel: str) -> None:
        """Tell the agent one chat's config values changed, then save it.

        The chat's complete values, read back from state as the reducer left
        them -- the reducer decides what a merge or a `replace` produces, and an
        agent re-deriving it would be a second reducer that could disagree.
        Validation already limited them to `chatMutable` properties.
        """
        session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
        if session is None:
            return
        if not await self._tell_chat_config(session, channel):
            await self._end_unconfigured_turn(session, channel)
        await self._persist(session)

    async def _end_unconfigured_turn(self, session: _Session, channel: str) -> None:
        """End the turn running on *channel* after its agent could not be told new values.

        The agent keeps running on the values it had, which the user has just replaced:
        more permissive, or simply not what they chose. The turn ends in error (not
        `turnCancelled`, which would read as the user's stop) and the agent is told to
        stop; later turns are refused until a delivery succeeds (`_run_turn`).
        """
        runner = session.runners.get(channel)
        if not session.running(channel):
            return
        if runner is not None and runner.sink is not None:
            with contextlib.suppress(Exception):
                await runner.sink.turn_failed(
                    "the agent could not be given the chat's new config, so the turn was stopped",
                    "chat.config",
                    resumable=False,
                )
        await self._cancel_turn(session, channel, "chat config could not be delivered")

    def _seed_chat(
        self, state: dict[str, Any], session_state: Any, source_chat: str | None = None
    ) -> None:
        """Give a chat being created its `config`, if its session has one (AHP 1.1.0).

        The one helper every creation path uses (`chat_config.seed_chat_config`):
        a chat does not inherit from its session, so the host sets its values
        when it creates it. From *source_chat* when there is one (a fork, a side
        chat, a worker's parent, a forked session's source), else the session's
        current value for each `chatMutable` property, which is what keeps a new
        chat behaving as it did when chats inherited.
        """
        config = seed_chat_config(
            session_state, self.sequencer.state_of(source_chat) if source_chat else None
        )
        if config is not None:
            state["config"] = config

    async def _tell_chat_config(self, session: _Session, chat: str) -> bool:
        """`ReconfiguresChats`, with the chat's complete values as the reducer left them.

        Nothing for a chat with no `config` (its session has none): an empty
        mapping would say "all defaults", which is not "unconfigured".

        Returns whether the agent now has the chat's values (or has none to be
        given). A failure is not forgiven: the chat joins `undelivered_chats`,
        whose turns are refused until a later delivery succeeds, because an
        agent that missed the values falls back to the session's -- possibly
        looser than the chat's own. `createChat` and `open_tool_chat` fail
        outright on ``False``.
        """
        agent = self._agent_for(session, chat)
        if not isinstance(agent, ReconfiguresChats):
            return True
        if not _has_chat_config(self.sequencer.state_of(chat)):
            session.undelivered_chats.discard(chat)
            return True
        try:
            await agent.chat_config_changed(
                chat, _chat_config_values(self.sequencer.state_of(chat))
            )
        except Exception:
            _log.exception("chat_config_changed failed for %s", chat)
            session.undelivered_chats.add(chat)
            return False
        session.undelivered_chats.discard(chat)
        return True

    async def _react_to_chat_working_directories(self, channel: str) -> None:
        """Tell the agent one chat's folder subset changed, then save it."""
        session = next((s for s in self._sessions.values() if channel in s.chat_uris), None)
        if session is None:
            return
        await self._tell_chat_directories(session, channel)
        await self._persist(session)

    async def _tell_chat_directories(self, session: _Session, chat: str) -> None:
        """`FollowsChatWorkingDirectories`, with the subset as the reducer left it."""
        agent = self._agent_for(session, chat)
        if not isinstance(agent, FollowsChatWorkingDirectories):
            return
        state = self.sequencer.state_of(chat)
        subset = state.get("workingDirectories") if isinstance(state, Mapping) else None
        try:
            await agent.chat_working_directories_changed(
                chat, [d for d in subset or () if isinstance(d, str)]
            )
        except Exception:
            _log.exception("chat_working_directories_changed failed for %s", chat)

    async def _run_turn(
        self,
        session: _Session,
        runner: TurnRunner,
        action: Mapping[str, Any],
        agent: AgentSession | None = None,
        *,
        resume: bool = False,
        principal: str | None = None,
    ) -> None:
        """Run one turn, then bring the root catalogue back in step.

        Deliberately mirrored at the two ends of the turn rather than per action.
        The spec sanctions exactly this: servers "MAY coalesce or debounce
        updates for noisy fields (for example, `modifiedAt` bumps while a turn is
        streaming)". Emitting per delta would be one root notification per token,
        to every connected client, to move a timestamp nobody is watching.
        """
        try:
            turn_id = action.get("turnId")
            foreign = session.chat_providers.get(runner.channel)
            if foreign is None:
                await self._resume_if_restored(session)
            elif foreign not in self.providers:
                # Restored with an agent this host no longer serves: the chat stays,
                # its turns say why they cannot run. (Never a fallback to another agent.)
                if isinstance(turn_id, str):
                    await runner.refuse(
                        turn_id,
                        f"this chat runs on the {foreign!r} agent, which this host does not serve",
                        "chat.provider",
                    )
                return
            elif session.guests.get(foreign) is None:
                await self._resume_guest(session, foreign)
            if agent is None:
                agent = self._agent_for(session, runner.channel)
            if runner.channel in session.undelivered_chats:
                # A later delivery may succeed where the first did not.
                await self._tell_chat_config(session, runner.channel)
            if runner.channel in session.undelivered_chats and isinstance(turn_id, str):
                await runner.refuse(
                    turn_id,
                    "the agent could not be given this chat's config, so the turn was not run",
                )
                return
            if resume and isinstance(turn_id, str):
                await runner.resume(agent, turn_id)
            else:
                await runner.run(agent, action, principal=principal)
        finally:
            # Retracted in a DETACHED task on purpose. This one is frequently
            # the task being cancelled, and a cancelled task cannot be relied on
            # to finish another await -- but a session left advertising input
            # nobody can answer stays `InputNeeded` until it is disposed.
            if runner.abandoned:
                self._spawn(self._retract_all(session, [r.id for r in runner.abandoned]))
            # Detached for the same reason, and unconditional: a turn cancelled
            # mid-tool would otherwise leave the session list advertising a tool
            # that stopped running, with nothing that ever comes back to clear
            # it. `set_activity` is a no-op when there is nothing to clear.
            if runner.sink is not None:
                self._spawn(runner.sink.set_activity(None))
            self._spawn(self._mark_unread(session))
            # Detached, and after the turn task has released the channel: this
            # starts the NEXT turn, and starting it from inside the finally of
            # the turn it follows would make this chat's slot overwrite itself
            # while this frame still owns it.
            if session.runners.get(runner.channel) is runner:
                del session.runners[runner.channel]
            session.steered.pop(runner.channel, None)
            self._spawn(self._drain_queue(session, runner.channel))
            with contextlib.suppress(Exception):
                await self._mirror_summary(session)

    # ─── observability ───────────────────────────────────────────────────

    # ─── automations ─────────────────────────────────────────────────────
    #
    # The catalogue channel, its client actions and commands, running a run,
    # and the scheduler. What is valid and when a schedule is due live in
    # `core/automations.py`; everything here needs the host.

    def _require_automations(self) -> AutomationStore:
        if self.automations is None:
            # Invariant 14: a declined feature names its reason. The spec's own
            # signal is the absent `automations` capability; this is for a
            # client that asks anyway.
            raise errors.AhpError(-32009, "this host does not run automations")
        return self.automations

    async def _ensure_automations(self) -> None:
        """Load the catalogue and start the scheduler, once.

        From `_ensure_root`, so both `restore()` and the first connection bring
        it up -- and a node whose embedder calls `restore()` at startup runs
        its schedules before anyone connects, which is the point of a
        schedule.
        """
        if self.automations is None or self._automations_ready:
            return
        self._automations_ready = True
        entries: list[dict[str, Any]] = []
        for record in await self.automations.load_all():
            if record.resource in self._automations:
                continue
            self._automations[record.resource] = record
            self._automation_owners[record.resource] = record.principal
            self._index_copies(record)
            self._claim_for(
                record.principal,
                record.resource,
                *(str(run.get("resource")) for run in record.runs),
            )
            repaired = False
            for run in record.runs:
                lifecycle = run.get("lifecycle")
                status = lifecycle.get("status") if isinstance(lifecycle, Mapping) else None
                if status not in TERMINAL_STATUSES:
                    # Nothing is executing it any more: the process that was is
                    # gone. Left `running`, it would read as in progress forever.
                    run["lifecycle"] = self._failed_lifecycle(
                        run, "the host stopped while this run was in progress"
                    )
                    repaired = True
                await self.sequencer.register_channel(
                    str(run.get("resource")), copy.deepcopy(run), "automationRun"
                )
                self._run_records[str(run.get("resource"))] = record
            if repaired:
                await self.automations.save(record)
            entries.append(self._automation_entry(record))
        await self.sequencer.register_channel(AUTOMATIONS_URI, {"entries": entries}, "automation")
        self.sequencer.set_view(AUTOMATIONS_URI, self._catalogue)
        self._scheduler = asyncio.create_task(self._schedule_loop())

    def _automation_entry(self, record: AutomationRecord) -> dict[str, Any]:
        """`AutomationEntry`: the definition plus what the host knows about it."""
        shown = self.automation_history * (1 + self._run_pages.get(record.resource, 0))
        runs: list[dict[str, Any]] = []
        terminal = 0
        for run in record.runs:
            lifecycle = run.get("lifecycle")
            status = lifecycle.get("status") if isinstance(lifecycle, Mapping) else None
            if status in TERMINAL_STATUSES:
                # "Active runs are not counted toward the limit."
                terminal += 1
                if terminal > shown:
                    continue
            runs.append(self._run_summary(run))
        entry: dict[str, Any] = {
            "resource": record.resource,
            "definition": copy.deepcopy(record.definition),
            "runs": runs,
            "operations": ["update", "remove", "run"],
            "createdAt": record.created_at,
            "modifiedAt": record.modified_at,
        }
        upcoming = next_run_at(record)
        if upcoming is not None:
            entry["nextRunAt"] = iso(upcoming)
        copies = [
            c
            for c in (
                self._copy_customization(record, e)
                for e in template_customizations(record.definition)
            )
            if c is not None
        ]
        if copies:
            # "Absent when the template has no customizations."
            entry["customizations"] = copies
        if record.run_count is not None and after_runs(record.definition) is not None:
            # "Absent when `disableConditions` contains no AfterRunsCondition."
            entry["runCount"] = record.run_count
        if terminal > shown:
            entry["runsNextCursor"] = str(shown)
        return entry

    @staticmethod
    def _run_summary(run: Mapping[str, Any]) -> dict[str, Any]:
        sessions = run.get("sessions")
        summary: dict[str, Any] = {
            "resource": run.get("resource"),
            "automation": run.get("automation"),
            "origin": copy.deepcopy(run.get("origin")),
            "lifecycle": copy.deepcopy(run.get("lifecycle")),
            "sessionCount": len(sessions) if isinstance(sessions, list) else 0,
        }
        if isinstance(run.get("primarySession"), str):
            summary["primarySession"] = run["primarySession"]
        return summary

    async def _publish_automation(self, record: AutomationRecord) -> None:
        # Only while it is still catalogued: a run finishing after its
        # automation was removed must not put the entry back.
        if self._automations.get(record.resource) is record:
            await self.sequencer.publish(
                AUTOMATIONS_URI,
                {"type": "automation/set", "automation": self._automation_entry(record)},
            )

    async def _save_automation(self, record: AutomationRecord) -> None:
        if self.automations is not None and self._automations.get(record.resource) is record:
            await self.automations.save(record)

    def _validate_automation_action(
        self, connection: Connection, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Reject what the reducers accept and the host cannot honour.

        Every automation request is checked against the channel it names as
        well as its payload. `automation/removed` is client-dispatchable and
        its reducer drops any entry it matches, so the gate on it is the only
        thing between a peer and the catalogue.
        """
        action_type = action.get("type")
        if action_type == "automationRun/cancelRequested":
            if self.sequencer.reducer_of(channel) != "automationRun":
                return "automationRun/cancelRequested belongs on an automation-run channel"
            state = self.sequencer.state_of(channel)
            lifecycle = state.get("lifecycle") if isinstance(state, Mapping) else None
            if not isinstance(lifecycle, Mapping) or lifecycle.get("status") in TERMINAL_STATUSES:
                # "The host revalidates that the run is non-terminal."
                return "the run has already finished"
            owner = self._record_of_run(channel)
            if owner is not None and not self._may_manage_automation(
                connection, channel, owner.principal
            ):
                return REJECTED_BY_POLICY
            return None
        if channel != AUTOMATIONS_URI or self.automations is None:
            return f"{action_type} belongs on {AUTOMATIONS_URI}"
        resource = action.get("resource")
        if not isinstance(resource, str):
            return f"{action_type} needs a resource"
        record = self._automations.get(resource)
        # One answer for "no such automation" and "not yours": which URIs exist
        # is the owner's to know.
        no_such = f"no automation {resource}"
        if action_type == "automation/createRequested":
            if self._names_principals() and self._principal_of(connection) is None:
                # It would be saved with no owner, which is everyone's.
                return REJECTED_BY_POLICY
            if not resource.startswith(AUTOMATION_SCHEME):
                return f"an automation resource must use the {AUTOMATION_SCHEME} scheme"
            if record is not None:
                if not self._may_manage_automation(connection, resource, record.principal):
                    return no_such
                return f"{resource} already exists"
            previous = self._automation_owners.get(resource)
            if previous is not None and previous != self._principal_of(connection):
                # A removed automation's URI stays its owner's: reusing it would
                # re-point the owner's replayed history at someone else.
                return no_such
            return (
                definition_rejection(action.get("definition"), self.providers)
                or self._template_directories_rejection(connection, resource, action["definition"])
                or self._chat_target_rejection(
                    connection, action["definition"], self._principal_of(connection)
                )
            )
        if record is None:
            # `automation/removed` of an unknown resource is specified as a
            # no-op; rejected rather than sequenced, so it cannot remove a
            # coincidentally matching entry some other way.
            return no_such
        if not self._may_manage_automation(connection, resource, record.principal):
            return no_such
        if action_type == "automation/updateRequested":
            changes = action.get("changes")
            if not isinstance(changes, Mapping):
                return "automation/updateRequested needs changes"
            patched = apply_patch(record.definition, changes)
            rejection = definition_rejection(patched, self.providers)
            if rejection is None and "session" in changes:
                rejection = self._template_directories_rejection(connection, resource, patched)
            if rejection is None and "target" in changes:
                rejection = self._chat_target_rejection(connection, patched, record.principal)
            return rejection
        if action_type == "automation/removed":
            return None
        return f"{action_type} is not an action this host accepts"

    def _chat_target_rejection(
        self, connection: Connection, definition: Mapping[str, Any], principal: str | None
    ) -> str | None:
        """A `chat` target's chat: "The host MUST reject a create or update
        request whose chat doesn't exist or that the automation may not drive."

        Driving it takes both: the connection may see the chat (the policy), and
        the automation's owner may send to its session (`_may_drive`). A worker
        chat takes no messages but its agent's, so it is no target either.
        """
        if target_kind(definition) != "chat":
            return None
        target = definition.get("target")
        chat = target.get("chat") if isinstance(target, Mapping) else None
        session = self._session_for(chat) if isinstance(chat, str) else None
        if (
            not isinstance(chat, str)
            or session is None
            or chat not in session.chat_uris
            or not self.policy.may_see_channel(connection.info, chat)
        ):
            return f"no chat {chat}"
        if not self._may_drive(principal, session) or chat in session.provider_chats:
            return f"this automation may not send to {chat}"
        return None

    def _pin_chat_target(self, definition: dict[str, Any]) -> None:
        """Set a `chat` target's `session` to the chat's owner, "replacing any
        submitted value, so clients can't write back an outdated session"."""
        target = definition.get("target")
        if target_kind(definition) != "chat" or not isinstance(target, dict):
            return
        chat = target.get("chat")
        session = self._session_for(chat) if isinstance(chat, str) else None
        if session is not None:
            target["session"] = session.uri

    async def _follow_moved_chats(self, chats: Collection[str], session_uri: str) -> None:
        """Keep `chat` targets on the chat's owner: "When the chat moves to
        another session, the host updates `session` and publishes the
        definition with `automation/set`." """
        for record in list(self._automations.values()):
            target = record.definition.get("target")
            if (
                target_kind(record.definition) == "chat"
                and isinstance(target, dict)
                and target.get("chat") in chats
                and target.get("session") != session_uri
            ):
                target["session"] = session_uri
                record.modified_at = iso(datetime.now(UTC))
                await self._save_automation(record)
                await self._publish_automation(record)

    def _template_directories_rejection(
        self, connection: Connection, resource: str, definition: Mapping[str, Any]
    ) -> str | None:
        """Every folder a session template names, through the same policy a
        `createSession` or `session/workingDirectorySet` asks.

        A run's session is created with no connection, so without this a peer
        who may not grant a folder could save an automation naming it and have
        the host grant it on their behalf. Only a template the action supplies
        is asked about: an update that leaves `session` alone grants nothing
        new, and the run asks again anyway (`_may_grant_for`).

        A policy that tells people apart is asked for the connection's principal
        (`may_grant_working_directory_for`), the automation's owner-to-be: the
        connection question asks about *resource*, which a create has not
        claimed yet, so an ownership policy would refuse even the owner's own
        folders. Without that hook the connection question stands.
        """
        session = definition.get("session")
        directories = session.get("workingDirectories") if isinstance(session, Mapping) else None
        principal = self._principal_of(connection)
        by_owner = self._names_principals() and callable(
            getattr(self.policy, "may_grant_working_directory_for", None)
        )
        for directory in directories if isinstance(directories, list) else ():
            if by_owner:
                granted = principal is not None and self._may_grant_for(
                    principal, resource, directory
                )
            else:
                granted = self.policy.may_grant_working_directory(
                    connection.info, resource, directory
                )
            if not granted:
                return f"working directory {directory} rejected by policy"
        return None

    async def _react_to_automation(
        self,
        channel: str,
        action: Mapping[str, Any],
        connection: Connection | None = None,
        copies: Mapping[str, PluginCopy] | None = None,
    ) -> None:
        action_type = action.get("type")
        if action_type == "automationRun/cancelRequested":
            await self._cancel_run(channel)
            return
        store = self.automations
        resource = action.get("resource")
        if store is None or not isinstance(resource, str):
            return
        now = datetime.now(UTC)
        if action_type == "automation/createRequested":
            definition = action.get("definition")
            if resource in self._automations or not isinstance(definition, Mapping):
                return
            stamp = iso(now)
            pinned = copy.deepcopy(dict(definition))
            self._pin_chat_target(pinned)
            created = AutomationRecord(
                resource=resource,
                definition=pinned,
                created_at=stamp,
                modified_at=stamp,
                run_count=0 if after_runs(definition) is not None else None,
                principal=self._principal_of(connection),
            )
            self._take_copies(created, created.definition, copies)
            self._automations[resource] = created
            self._automation_owners[resource] = created.principal
            self._claim_for(created.principal, resource)
            await store.save(created)
            await self._publish_automation(created)
        elif action_type == "automation/updateRequested":
            record = self._automations.get(resource)
            changes = action.get("changes")
            if record is None or not isinstance(changes, Mapping):
                return
            patched = apply_patch(record.definition, changes)
            # Revalidated: two updates can pass validation before either is
            # applied, and "the later action in server order wins" only holds
            # if each applies to the result of the one before.
            if definition_rejection(patched, self.providers) is not None:
                _log.warning("dropping an automation update that no longer applies to %s", resource)
                return
            schedule_moved = patched.get("triggers") != record.definition.get("triggers") or (
                patched.get("enabled") is True and record.definition.get("enabled") is not True
            )
            record.run_count = run_count_after_update(record, patched)
            self._pin_chat_target(patched)
            self._take_copies(record, patched, copies)
            record.definition = patched
            record.modified_at = iso(now)
            if schedule_moved:
                # A new schedule, or one just switched back on, starts from
                # now. Neither should catch up on occurrences it never had.
                reset_cursors(record, now)
            await store.save(record)
            await self._publish_automation(record)
        elif action_type == "automation/removed":
            # The reducer has already dropped the entry. Runs in flight carry
            # on -- their sessions are ordinary sessions -- but their channels
            # go with the automation that owned them once they finish.
            removed = self._automations.pop(resource, None)
            self._run_pages.pop(resource, None)
            if removed is not None:
                self._index_copies(removed, keep=False)
                await store.delete(resource)
                for run in removed.runs:
                    uri = str(run.get("resource"))
                    if uri not in self._run_tasks:
                        self._run_records.pop(uri, None)
                        await self.sequencer.drop_channel(uri)
        self._schedule_changed.set()

    def _take_copies(
        self,
        record: AutomationRecord,
        definition: Mapping[str, Any],
        fresh: Mapping[str, PluginCopy] | None,
    ) -> None:
        """Set the record's copies to exactly the plugins *definition* names.

        A fresh capture wins; an unchanged entry keeps its copy; a plugin the
        template no longer names is dropped with its copy.
        """
        fresh = fresh or {}
        kept: dict[str, PluginCopy] = {}
        for entry in template_customizations(definition):
            plugin_id = str(entry.get("id"))
            if plugin_id in fresh:
                kept[plugin_id] = fresh[plugin_id]
            elif plugin_id in record.captures and record.captures[plugin_id].matches(entry):
                kept[plugin_id] = record.captures[plugin_id]
        record.captures = kept
        self._index_copies(record)

    def _copy_customization(
        self, record: AutomationRecord, entry: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """The `PluginCustomization` for one captured template entry.

        Served under the host's own URI, with `children` worked out the way a
        live client's plugin's are -- and no `clientId`, "because the copy no
        longer depends on a client".
        """
        copy_ = record.captures.get(str(entry.get("id")))
        if copy_ is None:
            return None
        root = copy_root(record.resource, copy_.plugin_id)
        owner = {"id": copy_.plugin_id, "name": copy_.name}
        children: list[Any] = []
        if copy_.single_file:
            ((filename, _),) = copy_.files.items()
            children = self._single_file_children(owner, f"{root}/{filename}")
        for path, data in sorted(copy_.files.items()) if not copy_.single_file else ():
            # Every captured file, not only the top level a live expansion
            # walks: the copy is already in hand, so the Open Plugins layout
            # (`skills/<name>/SKILL.md`, `agents/<file>.md`) costs nothing to
            # see. Classified the same way, by suffix then parent directory.
            name = path.rsplit("/", 1)[-1]
            child = _child_customization(owner, f"{root}/{path}", name, data)
            if child is None:
                continue
            # Ids by PATH: two skills are both `SKILL.md`.
            child["id"] = f"{copy_.plugin_id}/{path}"
            untitled = not _title_of(data.decode(errors="replace"))
            if name.lower() == "skill.md" and "/" in path and untitled:
                # No front-matter name: the directory names the skill.
                child["name"] = path.rsplit("/", 2)[-2]
            children.append(child)
        customization: dict[str, Any] = {
            "type": "plugin",
            "id": copy_.plugin_id,
            "uri": root,
            "name": copy_.name,
            "children": children,
            "load": {"kind": "loaded"},
        }
        return customization

    def _plugin_copy_at(self, uri: str) -> tuple[PluginCopy, str] | None:
        """The captured plugin, and the path in it, that a copy URI names."""
        parts = split_copy_uri(uri)
        if parts is None:
            return None
        owner, plugin_id, path = parts
        record = self._copy_records.get((owner, plugin_id))
        copy_ = record.captures.get(plugin_id) if record is not None else None
        return (copy_, path) if copy_ is not None else None

    def _automation_named(
        self, connection: Connection, params: Mapping[str, Any], verb: str
    ) -> AutomationRecord:
        self._require_automations()
        resource = params.get("automation")
        if not isinstance(resource, str):
            raise errors.invalid_params("automation is required")
        if not self.policy.may_see_channel(connection.info, AUTOMATIONS_URI):
            raise errors.AhpError(-32009, f"Not permitted to {verb} {resource}")
        record = self._automations.get(resource)
        if record is None or not self._may_manage_automation(
            connection, resource, record.principal
        ):
            # One answer for "no such automation" and "not yours": which URIs
            # exist is the owner's to know.
            raise errors.AhpError(-32008, f"No such automation: {resource}")
        return record

    def _validate_automation(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """`validateAutomation` (1.2.0, unreleased): what a create or update
        would make of *definition*, without saving it or starting a run.

        The same checks as `_validate_automation_action`, so a definition that
        comes back without an `error` is accepted unless state moves in between.
        Those checks stop at the first problem and name no field, so there is at
        most one problem and it has no `path`. The returned definition is what
        the host would store: a `chat` target's `session` pinned to the chat's
        owner.
        """
        self._require_automations()
        channel = params.get("channel")
        if not isinstance(channel, str) or canonical_channel(channel) != AUTOMATIONS_URI:
            raise errors.invalid_params(f"validateAutomation belongs on {AUTOMATIONS_URI}")
        definition = params.get("definition")
        if not isinstance(definition, Mapping):
            raise errors.invalid_params("definition is required")
        resource = params.get("automation")
        if resource is None:
            if not self.policy.may_see_channel(connection.info, AUTOMATIONS_URI):
                raise errors.AhpError(-32009, "Not permitted to validate automations")
            principal = self._principal_of(connection)
            if self._names_principals() and principal is None:
                # A create from this connection would be refused the same way.
                rejection: str | None = "rejected by policy"
            else:
                # No resource is claimed yet, so a folder is asked about for the
                # catalogue itself; the create asks again for the real URI.
                rejection = definition_rejection(
                    definition, self.providers
                ) or self._template_directories_rejection(connection, AUTOMATIONS_URI, definition)
        else:
            # `NotFound` for an unknown automation, and for one that is not
            # the caller's: which URIs exist is the owner's to know.
            record = self._automation_named(connection, params, "validate")
            resource = record.resource
            principal = record.principal
            rejection = definition_rejection(definition, self.providers)
            if rejection is None and definition.get("session") != record.definition.get("session"):
                rejection = self._template_directories_rejection(connection, resource, definition)
            if rejection is None and definition.get("target") != record.definition.get("target"):
                rejection = self._chat_target_rejection(connection, definition, principal)
        if resource is None and rejection is None:
            rejection = self._chat_target_rejection(connection, definition, principal)
        normalized = copy.deepcopy(dict(definition))
        self._pin_chat_target(normalized)
        problems = [] if rejection is None else [{"message": rejection, "severity": "error"}]
        return {"definition": normalized, "problems": problems}

    async def _run_automation(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        record = self._automation_named(connection, params, "run")
        request_id = params.get("requestId")
        if not isinstance(request_id, str) or not request_id:
            raise errors.invalid_params("requestId is required")
        existing = record.requests.get(request_id)
        if existing is not None:
            # "Retrying with the same key and automation MUST return the
            # original run URI rather than create another run."
            return {"resource": existing}
        self._audit("automation.run", connection, channel=record.resource)
        run = await self._start_run(record, {"kind": "manual"}, request_id=request_id)
        return {"resource": run}

    async def _fetch_automation_runs(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        record = self._automation_named(connection, params, "observe")
        cursor = params.get("cursor")
        pages = self._run_pages.get(record.resource, 0)
        if isinstance(cursor, str) and cursor.isascii() and cursor.isdecimal():
            # The cursor is how many terminal runs the caller already has; the
            # next page is one history-limit's worth past it. `max` so a stale
            # cursor from another subscriber never shrinks what is shown.
            pages = max(pages, int(cursor) // self.automation_history)
        elif cursor is None:
            # "Omit to request the first page not already included."
            pages += 1
        else:
            raise errors.invalid_params("cursor is not one this host issued")
        self._run_pages[record.resource] = pages
        # "The response only acknowledges the request. The updated full state
        # arrives through `automation/set`."
        await self._publish_automation(record)
        return {}

    def _prune_runs(self, record: AutomationRecord) -> list[str]:
        """Drop terminal runs past `_RETAINED_RUNS`, oldest first."""
        kept: list[dict[str, Any]] = []
        dropped: list[str] = []
        terminal = 0
        for run in record.runs:
            lifecycle = run.get("lifecycle")
            if isinstance(lifecycle, Mapping) and lifecycle.get("status") in TERMINAL_STATUSES:
                terminal += 1
                if terminal > _RETAINED_RUNS:
                    dropped.append(str(run.get("resource")))
                    continue
            kept.append(run)
        record.runs = kept
        if dropped:
            gone = set(dropped)
            record.requests = {k: v for k, v in record.requests.items() if v not in gone}
        return dropped

    async def _start_run(
        self,
        record: AutomationRecord,
        origin: Mapping[str, Any],
        *,
        request_id: str | None = None,
    ) -> str:
        """Create a run, persist it, and set it going. Returns its URI."""
        run_uri = f"ahp-automation-run:/{uuid.uuid4()}"
        run: dict[str, Any] = {
            "resource": run_uri,
            "automation": record.resource,
            "origin": dict(origin),
            "lifecycle": {"status": "pending", "createdAt": now_iso()},
            "sessions": [],
        }
        record.runs.insert(0, run)
        if request_id is not None:
            record.requests[request_id] = run_uri
        for dropped in self._prune_runs(record):
            self._run_records.pop(dropped, None)
            await self.sequencer.drop_channel(dropped)
        await self.sequencer.register_channel(run_uri, copy.deepcopy(run), "automationRun")
        self._run_records[run_uri] = record
        self._claim_for(record.principal, run_uri)
        # "The host persists the run before beginning session side effects."
        await self._save_automation(record)
        await self._publish_automation(record)
        task = asyncio.create_task(self._execute_run(record, run_uri))
        self._run_tasks[run_uri] = task
        task.add_done_callback(lambda _: self._run_tasks.pop(run_uri, None))
        return run_uri

    async def _run_changed(
        self, record: AutomationRecord, run_uri: str, action: dict[str, Any]
    ) -> None:
        """Publish one run action, and mirror it into the record and catalogue."""
        await self.sequencer.publish(run_uri, action)
        state = self.sequencer.state_of(run_uri)
        run = record.run(run_uri)
        if run is not None and isinstance(state, Mapping):
            run.clear()
            run.update(copy.deepcopy(dict(state)))
        await self._save_automation(record)
        await self._publish_automation(record)

    @staticmethod
    def _failed_lifecycle(run: Mapping[str, Any], message: str) -> dict[str, Any]:
        previous = run.get("lifecycle")
        previous = previous if isinstance(previous, Mapping) else {}
        lifecycle: dict[str, Any] = {
            "status": "failed",
            "createdAt": previous.get("createdAt", now_iso()),
            "completedAt": now_iso(),
            "error": {"message": message},
        }
        if "startedAt" in previous:
            lifecycle["startedAt"] = previous["startedAt"]
        return lifecycle

    async def _finish_run(
        self, record: AutomationRecord, run_uri: str, status: str, error: str | None = None
    ) -> None:
        self._cancelled_runs.discard(run_uri)
        state = self.sequencer.state_of(run_uri)
        if not isinstance(state, Mapping):
            return
        if status == "failed":
            lifecycle = self._failed_lifecycle(state, error or "the run failed")
        else:
            previous = state.get("lifecycle")
            previous = previous if isinstance(previous, Mapping) else {}
            lifecycle = {
                "status": status,
                "createdAt": previous.get("createdAt", now_iso()),
                "completedAt": now_iso(),
            }
            if "startedAt" in previous:
                lifecycle["startedAt"] = previous["startedAt"]
        await self._run_changed(
            record, run_uri, {"type": "automationRun/lifecycleChanged", "lifecycle": lifecycle}
        )

    async def _execute_run(self, record: AutomationRecord, run_uri: str) -> None:
        """One run, wherever its target sends it, followed to its end.

        `newSession` (the default) creates a session from the template. A
        `previousSession` run continues the session of the run before it when
        that is still usable, and otherwise creates one; a `chat` run queues
        its message in that chat and never creates a session. The last two are
        resolved one run at a time per automation, in creation order: tasks
        start in the order `_start_run` made them and reach the lock before
        anything else is awaited, and `asyncio.Lock` wakes waiters in order.

        A turn that stops for a tool confirmation leaves the run `running`:
        "Linked `SessionState.status` and `SessionState.inputNeeded` remain
        authoritative for whether user attention ... is required."
        """
        try:
            definition = copy.deepcopy(record.definition)
            template = definition.get("session")
            template = template if isinstance(template, Mapping) else {}
            kind = target_kind(definition)
            if kind not in ("previousSession", "chat"):
                await self._run_in_new_session(record, run_uri, definition, template)
                return
            lock = self._target_locks.setdefault(record.resource, asyncio.Lock())
            await lock.acquire()
            held = True

            def release() -> None:
                nonlocal held
                if held:
                    held = False
                    lock.release()

            try:
                if kind == "chat":
                    await self._run_in_chat(record, run_uri, definition, template, release)
                    return
                reused = self._reusable_session(record, template)
                if reused is None:
                    await self._run_in_new_session(
                        record, run_uri, definition, template, on_turn=release
                    )
                    return
                await self._deliver_run(
                    record, run_uri, definition, template, reused, reused.chat_uri, release
                )
            finally:
                release()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.exception("automation run %s failed", run_uri)
            await self._finish_run(record, run_uri, "failed", f"{type(exc).__name__}: {exc}")

    async def _run_in_new_session(
        self,
        record: AutomationRecord,
        run_uri: str,
        definition: Mapping[str, Any],
        template: Mapping[str, Any],
        *,
        on_turn: Callable[[], None] | None = None,
    ) -> None:
        """A fresh session from the template, the saved message as its first
        turn, and the run's lifecycle following that turn to its end.

        *on_turn* is called once the turn has started: the moment a later
        `previousSession` run may queue behind it. (Returning sooner releases
        the caller's lock anyway.)
        """
        provider_id = template.get("provider", self.provider.agent.provider)
        if provider_id not in self.providers:
            # "The host revalidates every selection when the run starts."
            await self._finish_run(
                record, run_uri, "failed", f"no agent for provider {provider_id!r}"
            )
            return
        credentials: RunCredential | None = None
        if self.run_credentials is not None:
            lookup_failed = False
            try:
                credentials = await self.run_credentials.for_run(record.principal, record)
            except Exception:
                lookup_failed = True
                _log.warning("run_credentials.for_run failed; treating as none", exc_info=True)
            if credentials is None:
                reason = (
                    "credentials lookup failed" if lookup_failed else "no credentials for owner"
                )
                await self._finish_run(record, run_uri, "failed", reason)
                return
        params: dict[str, Any] = {
            # Minted in the shape VS Code mints its own, `<provider>:/<uuid>`.
            "channel": f"{provider_id}:/{uuid.uuid4()}",
            "provider": provider_id,
        }
        for key in ("workingDirectories", "config"):
            if key in template:
                params[key] = copy.deepcopy(template[key])
        title = definition.get("title")
        bring_up = await self._new_session(
            None,
            params,
            origin={"kind": "automation", "automation": record.resource, "run": run_uri},
            principal=record.principal,
            title=title if isinstance(title, str) and title else None,
            credentials=credentials,
        )
        session_uri = params["channel"]
        await self._link_run(record, run_uri, session_uri)
        await bring_up
        session = self._sessions.get(session_uri)
        state = self.sequencer.state_of(session_uri)
        if session is None or not isinstance(state, Mapping) or state.get("lifecycle") != "ready":
            await self._finish_run(
                record, run_uri, "failed", "the run's session could not be created"
            )
            return
        if run_uri in self._cancelled_runs:
            await self._finish_run(record, run_uri, "cancelled")
            return
        # "Every run session receives these plugins in
        # `SessionState.customizations`, with the enablement from the
        # matching template entry" -- before the turn, so the agent has
        # them from its first message.
        for entry in template_customizations(definition):
            customization = self._copy_customization(record, entry)
            if customization is None:
                continue
            if isinstance(entry.get("enablement"), list):
                customization["enablement"] = copy.deepcopy(entry["enablement"])
            session.contributed_customizations.add(str(customization["id"]))
            await self.sequencer.publish(
                session_uri,
                {"type": "session/customizationUpdated", "customization": customization},
            )
        await self._mark_running(record, run_uri)
        message = self._run_message(definition, template)
        if message is None:
            await self._finish_run(record, run_uri, "failed", "the automation has no message")
            return
        if run_uri in self._cancelled_runs:
            # Again, now that nothing is awaited before the turn starts: the
            # check above was several awaits ago, and a cancel that arrived
            # since found no turn to stop and left it to this method.
            await self._finish_run(record, run_uri, "cancelled")
            return
        turn_id = str(uuid.uuid4())
        started = {
            "type": "chat/turnStarted",
            "turnId": turn_id,
            "startedAt": now_iso(),
            "message": message,
        }
        await self.sequencer.publish(session.chat_uri, started)
        await self._start_turn(session, session.chat_uri, started)
        turn = session.turns.get(session.chat_uri)
        if on_turn is not None:
            on_turn()
        if turn is not None:
            await asyncio.wait({turn})
        await self._settle_run(record, run_uri, session.chat_uri, turn_id)

    async def _link_run(self, record: AutomationRecord, run_uri: str, session_uri: str) -> None:
        """`automationRun/sessionSet`, then make it the run's primary session --
        and remember it as the one a `previousSession` run continues."""
        await self._run_changed(
            record, run_uri, {"type": "automationRun/sessionSet", "session": session_uri}
        )
        record.last_session = session_uri
        await self._run_changed(
            record,
            run_uri,
            {"type": "automationRun/primarySessionChanged", "primarySession": session_uri},
        )

    async def _mark_running(self, record: AutomationRecord, run_uri: str) -> None:
        created = self.sequencer.state_of(run_uri)
        previous = created.get("lifecycle") if isinstance(created, Mapping) else None
        await self._run_changed(
            record,
            run_uri,
            {
                "type": "automationRun/lifecycleChanged",
                "lifecycle": {
                    "status": "running",
                    "createdAt": previous.get("createdAt", now_iso())
                    if isinstance(previous, Mapping)
                    else now_iso(),
                    "startedAt": now_iso(),
                },
            },
        )

    @staticmethod
    def _run_message(
        definition: Mapping[str, Any], template: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """The message a run sends, with the template's `model` and `agent`
        on it unless it names its own -- the message is where a turn carries
        them, for a new session and a reused one alike."""
        message = copy.deepcopy(definition.get("message"))
        if not isinstance(message, dict):
            return None
        for key in ("model", "agent"):
            if key in template and key not in message:
                message[key] = copy.deepcopy(template[key])
        return message

    # ─── runs that send to an existing chat ─────────────────────────────────

    def _may_drive(self, principal: str | None, session: _Session) -> bool:
        """Whether an automation owned by *principal* may send to *session*.

        A session with no principal is everyone's; one with a principal is
        only its owner's, so an automation cannot be pointed at someone
        else's conversation.
        """
        return session.principal is None or session.principal == principal

    def _session_is_archived(self, session: _Session) -> bool:
        state = self.sequencer.state_of(session.uri)
        status = state.get("status") if isinstance(state, Mapping) else None
        return isinstance(status, int) and bool(status & SessionStatus.IS_ARCHIVED)

    def _reusable_session(
        self, record: AutomationRecord, template: Mapping[str, Any]
    ) -> _Session | None:
        """The session a `previousSession` run continues, if it is still usable.

        The previous run's session is the `primarySession` of the most recently
        created earlier run that has one (`AutomationRecord.last_session`, or
        the run history for a record written before that field). It is never
        usable when it was removed or archived, has no default chat, or the
        automation may no longer drive it; and this host also starts over when
        the template now names another agent, since the session would keep the
        old one.
        """
        uri = record.last_session or next(
            (
                str(run["primarySession"])
                for run in record.runs
                if isinstance(run.get("primarySession"), str)
            ),
            None,
        )
        session = self._sessions.get(uri) if uri is not None else None
        if session is None:
            return None
        state = self.sequencer.state_of(session.uri)
        if not isinstance(state, Mapping) or state.get("lifecycle") != "ready":
            return None
        if self._session_is_archived(session) or not isinstance(
            self.sequencer.state_of(session.chat_uri), Mapping
        ):
            return None
        if not self._may_drive(record.principal, session):
            return None
        provider_id = template.get("provider", self.provider.agent.provider)
        if provider_id != session.provider_id:
            return None
        return session

    async def _run_in_chat(
        self,
        record: AutomationRecord,
        run_uri: str,
        definition: Mapping[str, Any],
        template: Mapping[str, Any],
        release: Callable[[], None],
    ) -> None:
        """A `chat` run: the message queued in that chat. Never a new session."""
        target = definition.get("target")
        chat = target.get("chat") if isinstance(target, Mapping) else None
        session = self._session_for(chat) if isinstance(chat, str) else None
        if (
            not isinstance(chat, str)
            or session is None
            or chat not in session.chat_uris
            or not isinstance(self.sequencer.state_of(chat), Mapping)
        ):
            await self._finish_run(record, run_uri, "failed", "the automation's chat is gone")
            return
        if not self._may_drive(record.principal, session) or chat in session.provider_chats:
            await self._finish_run(
                record, run_uri, "failed", "the automation may no longer send to its chat"
            )
            return
        await self._deliver_run(record, run_uri, definition, template, session, chat, release)

    async def _deliver_run(
        self,
        record: AutomationRecord,
        run_uri: str,
        definition: Mapping[str, Any],
        template: Mapping[str, Any],
        session: _Session,
        chat: str,
        release: Callable[[], None],
    ) -> None:
        """Queue the run's message in *chat* and follow it to its end.

        The session is linked first, then the message goes in as a **queued**
        pending message -- "It never steers an active turn: a busy chat starts
        it after the current turn, and an idle chat starts it right away" --
        and *release* lets the next run of this automation resolve its target
        behind it. Nothing of the template but `model` and `agent` is applied:
        the session keeps its agent, configuration and folders.
        """
        message = self._run_message(definition, template)
        if message is None:
            await self._finish_run(record, run_uri, "failed", "the automation has no message")
            return
        await self._link_run(record, run_uri, session.uri)
        if run_uri in self._cancelled_runs:
            await self._finish_run(record, run_uri, "cancelled")
            return
        delivery = _Delivery(
            run_uri=run_uri,
            session_uri=session.uri,
            chat_uri=chat,
            outcome=asyncio.get_running_loop().create_future(),
        )
        self._deliveries[run_uri] = delivery
        try:
            await self.sequencer.publish(
                chat,
                {
                    "type": "chat/pendingMessageSet",
                    "kind": _PENDING_QUEUED,
                    "id": run_uri,
                    "message": message,
                },
            )
            release()
            await self._drain_queue(session, chat)
            kind, detail, task = await delivery.outcome
            if kind == "cancelled":
                await self._finish_run(record, run_uri, "cancelled")
                return
            if kind == "failed":
                await self._finish_run(record, run_uri, "failed", str(detail))
                return
            await self._mark_running(record, run_uri)
            if task is not None:
                await asyncio.wait({task})
            await self._settle_run(record, run_uri, chat, str(detail))
        finally:
            self._deliveries.pop(run_uri, None)

    async def _withdraw_delivery(self, delivery: _Delivery) -> None:
        """Take a run's message back out of its chat's queue, if it is there."""
        state = self.sequencer.state_of(delivery.chat_uri)
        if any(
            kind == _PENDING_QUEUED and entry.get("id") == delivery.run_uri
            for kind, entry in _pending_entries(state)
        ):
            await self.sequencer.publish(
                delivery.chat_uri,
                {
                    "type": "chat/pendingMessageRemoved",
                    "kind": _PENDING_QUEUED,
                    "id": delivery.run_uri,
                },
            )

    async def _abandon_deliveries(self, chats: Collection[str], reason: str) -> None:
        """Fail every run still waiting in one of *chats*: "If the session
        becomes unusable before a turn starts from the message, the host
        removes the queued message, if its chat still exists, and the run
        fails." Called before the chat goes, so the removal still lands."""
        for delivery in list(self._deliveries.values()):
            if delivery.chat_uri in chats and not delivery.outcome.done():
                await self._withdraw_delivery(delivery)
                delivery.settle("failed", reason)

    async def _settle_run(
        self, record: AutomationRecord, run_uri: str, chat_uri: str, turn_id: str
    ) -> None:
        """The run ends as its turn did."""
        state = self.sequencer.state_of(chat_uri)
        turns = state.get("turns") if isinstance(state, Mapping) else None
        ended = next(
            (
                turn
                for turn in reversed(turns if isinstance(turns, list) else [])
                if isinstance(turn, Mapping) and turn.get("id") == turn_id
            ),
            None,
        )
        outcome = ended.get("state") if ended is not None else None
        if outcome == "cancelled" or run_uri in self._cancelled_runs:
            # Cancellation first: a turn that reached `complete` before the
            # cancel reached it still ran for a run someone asked to stop.
            await self._finish_run(record, run_uri, "cancelled")
        elif outcome == "complete":
            await self._finish_run(record, run_uri, "completed")
        else:
            await self._finish_run(record, run_uri, "failed", "the run's turn ended in an error")

    async def _cancel_run(self, run_uri: str) -> None:
        record = self._record_of_run(run_uri)
        if record is None:
            return
        self._cancelled_runs.add(run_uri)
        delivery = self._deliveries.get(run_uri)
        if delivery is not None:
            # Its message waits in, or has started a turn in, a chat it shares
            # with other turns: "Cancelling the run removes its queued
            # message, or cancels its turn if the turn has started. It never
            # affects other turns in the session."
            if not delivery.outcome.done():
                await self._withdraw_delivery(delivery)
                delivery.settle("cancelled")
                return
            owner = self._sessions.get(delivery.session_uri) or self._session_for(delivery.chat_uri)
            if (
                owner is not None
                and delivery.task is not None
                and owner.turns.get(delivery.chat_uri) is delivery.task
            ):
                await self._cancel_turn(owner, delivery.chat_uri, "automation run cancelled")
            return
        state = self.sequencer.state_of(run_uri)
        primary = state.get("primarySession") if isinstance(state, Mapping) else None
        session = self._sessions.get(primary) if isinstance(primary, str) else None
        if session is not None and session.chat_uri in session.turns:
            # The turn's end settles the run, as `cancelled`.
            await self._cancel_turn(session, session.chat_uri, "automation run cancelled")
            return
        task = self._run_tasks.get(run_uri)
        if task is not None and session is None:
            # Still pending: nothing has started that needs stopping.
            task.cancel()
            await self._finish_run(record, run_uri, "cancelled")
        # Otherwise the session is coming up; `_execute_run` sees the request
        # before it starts the turn.

    async def run_due_automations(self, now: datetime | None = None) -> int:
        """Start every run a schedule asks for at `now`. Returns how many.

        The scheduler calls this; it is public so an embedder with its own
        clock (or a test) can drive schedules without waiting for one.
        """
        await self._ensure_automations()
        if self._draining:
            # Paused, not skipped: no cursor moves, so what was due is still
            # due -- and comes back as a catch-up on the next process.
            return 0
        now = now or datetime.now(UTC)
        started = 0
        for record in list(self._automations.values()):
            if record.definition.get("enabled") is True and disable_condition_reached(record, now):
                # Met before anything was due -- an `afterDate` that passed
                # while the host was down, or an automation re-enabled with
                # its date already gone.
                await self._disable_automation(record, now)
                continue
            due = due_occurrences(record, now)
            if not due:
                continue
            record.cursors.update(due.cursors)
            record.fired.update(due.fired)
            if not due.occurrences:
                # Skipped misfires still move `nextRunAt`.
                await self._save_automation(record)
                await self._publish_automation(record)
            for occurrence in due.occurrences:
                origin: dict[str, Any] = {
                    "kind": "trigger",
                    "triggerId": occurrence.trigger_id,
                    "scheduledFor": iso(occurrence.scheduled_for),
                }
                if occurrence.catch_up:
                    origin["catchUp"] = True
                if disable_condition_reached(record, now):
                    # A catch-up and an on-time run due together can be one
                    # more than the allowance has left.
                    await self._disable_automation(record, now)
                    break
                if record.run_count is not None:
                    # Counted at ADMISSION, so a slot is spent "even if that
                    # run is later cancelled or fails before startup" -- and
                    # saved with the run `_start_run` records next.
                    record.run_count += 1
                await self._start_run(record, origin)
                started += 1
            if record.definition.get("enabled") is True and disable_condition_reached(record, now):
                # The run just admitted used the last of the allowance: stop
                # now, so `enabled` says so, rather than at the next tick.
                await self._disable_automation(record, now)
        return started

    async def _disable_automation(self, record: AutomationRecord, now: datetime) -> None:
        """A disable condition was met: `enabled` goes false; the conditions stay.

        "Meeting any condition sets `enabled` to `false`, while the definition
        retains its `disableConditions`." Only scheduling stops -- `run` stays
        in `operations`, since manual runs are never blocked.
        """
        record.definition["enabled"] = False
        record.modified_at = iso(now)
        await self._save_automation(record)
        await self._publish_automation(record)

    async def _schedule_loop(self) -> None:
        while True:
            self._schedule_changed.clear()
            try:
                await self.run_due_automations()
            except Exception:
                _log.exception("automation scheduler tick failed")
            delay = _SCHEDULER_TICK
            now = datetime.now(UTC)
            for record in self._automations.values():
                upcoming = next_run_at(record)
                if upcoming is not None:
                    delay = min(delay, max(0.5, (upcoming - now).total_seconds()))
                deadline = after_date(record.definition)
                if deadline is not None and record.definition.get("enabled") is True:
                    # Wake for an `afterDate` too, so `enabled` turns false when
                    # the date passes rather than up to a tick later.
                    delay = min(delay, max(0.5, (deadline - now).total_seconds()))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._schedule_changed.wait(), delay)

    def _audit(
        self,
        kind: str,
        connection: Connection | None,
        *,
        channel: str | None = None,
        allowed: bool = True,
        reason: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        emit(
            self.audit,
            AuditEvent(
                kind=kind,
                client_id=(connection.client_id or None) if connection is not None else None,
                peer=connection.peer if connection is not None else None,
                channel=channel,
                allowed=allowed,
                reason=reason,
                detail=detail or {},
            ),
        )

    def origin_turn(self, chat_uri: str) -> OriginTurn | None:
        """The turn the worker chat *chat_uri* works for, or ``None``.

        The same answer a provider gets from `ResolvesOriginTurn.origin_turn`,
        for an embedder that holds the host instead (a `Policy` consulted for a
        worker's credential): ``None`` for any chat that is not a worker chat a
        provider opened, or whose parent had no active turn at the time.
        """
        for session in self._sessions.values():
            found = session.origin_turns.get(chat_uri)
            if found is not None:
                return found
        return None

    def counters(self) -> dict[str, int]:
        """A few numbers, without reaching into private attributes.

        "The port is open" is a weak liveness signal for a process whose
        interesting failure modes -- a wedged sequencer, a provider that stopped
        answering, suspended requests nobody will resolve -- all keep the port
        open. `pending` is the one to watch: it only grows when providers are
        waiting on clients that are not answering.

        Deliberately not a metrics endpoint. What scrapes this is the
        embedder's; what it means is documented here.
        """
        return {
            "connections": len(self._connections),
            "sessions": len(self._sessions),
            "activeTurns": sum(len(s.running()) for s in self._sessions.values()),
            "pendingRequests": len(self.pending),
            "watches": len(self._watches),
            "channels": self.sequencer.channel_count,
            "serverSeq": self.sequencer.server_seq,
            # Connections closed because the peer stopped reading. A non-zero
            # value here explains disconnects that otherwise look mysterious,
            # and a climbing one means a client or a proxy is not draining.
            "outboxOverflows": self._outbox_overflows,
        }

    # ─── shutdown ────────────────────────────────────────────────────────

    @property
    def draining(self) -> bool:
        """Whether the host has stopped taking on new work (see `begin_drain`)."""
        return self._draining

    def begin_drain(self) -> None:
        """Stop starting work, and let what is running finish. Idempotent.

        Connections stay open and clients keep being served -- a restart should
        be something a user watches their turn ride out, not a disconnect. What
        stops is *starting*: a client's new turn is queued instead (see
        `_queue_instead_of_starting`), a queued message is not picked up, and
        the automation scheduler stops firing.
        """
        self._draining = True

    async def drain(self, timeout: float) -> list[str]:
        """Drain the host: wait for running turns and automation runs, up to *timeout*.

        Returns the chat URIs whose turns were still running at the deadline --
        empty when everything finished. A turn parked on an input request or a
        tool confirmation counts as running: the user may well be about to
        answer it, and cutting it off is exactly what a drain is for avoiding.

        The chats returned are also remembered on their sessions, so the
        `aclose()` that follows records them as *interrupted by a restart*
        rather than by a crash.
        """
        self.begin_drain()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            # Read fresh on every pass: a run admitted a moment ago must not be
            # missed because the set was taken before it existed.
            live = [t for s in self._sessions.values() for t in s.running()]
            live += [t for t in self._run_tasks.values() if not t.done()]
            remaining = deadline - time.monotonic()
            if not live or remaining <= 0:
                break
            await asyncio.wait(live, timeout=remaining)
        # Automation runs are not resumed: the run's task goes down with the
        # host and the next start settles the run as failed ("the host
        # stopped"). Resuming its turn anyway would leave an agent working
        # that no run is attached to, the catalogue saying "failed" while it
        # does. They are still REPORTED as unfinished -- they were cut off --
        # just not recorded for resuming.
        # Nor is any later turn in a session a run created, its run over or not
        # (`_started_by_automation`).
        in_runs = self._live_run_sessions()
        unfinished: list[str] = []
        for session in self._sessions.values():
            for chat, task in session.turns.items():
                if not task.done():
                    if session.uri not in in_runs and not self._started_by_automation(session):
                        session.interrupted.add(chat)
                    unfinished.append(chat)
        return unfinished

    def _live_run_sessions(self) -> set[str]:
        """The sessions of automation runs whose task is still alive."""
        sessions: set[str] = set()
        for run_uri, task in self._run_tasks.items():
            if task.done():
                continue
            state = self.sequencer.state_of(run_uri)
            if not isinstance(state, Mapping):
                continue
            primary = state.get("primarySession")
            if isinstance(primary, str):
                sessions.add(primary)
            listed = state.get("sessions")
            if isinstance(listed, list):
                sessions.update(s for s in listed if isinstance(s, str))
        return sessions

    async def aclose(self) -> None:
        await self._model_responses.aclose()
        await self._searches.aclose()
        for session in self._sessions.values():
            if session.interrupted:
                # Only what is STILL running: a turn that finished between the
                # drain's deadline and now was not interrupted by anything.
                session.interrupted &= {c for c, t in session.turns.items() if not t.done()}
        # Every session is written before anything is cancelled. The list of
        # interrupted chats has to reach the store before the agent goes: it is
        # the one thing the next process cannot work out for itself. So do the
        # open requests and the active turns as they were, and `resume_state_of`
        # is asked while the agents are still alive. A message queued while the
        # host drained (the one thing a drain accepts and does not run) changes
        # nothing the normal paths persist on, and is written here too.
        # Everything shutdown does afterwards (cancelling turns, retracting their
        # requests) is the process stopping, not the sessions changing, and
        # `_closing` keeps it out of the store.
        for session in list(self._sessions.values()):
            with contextlib.suppress(Exception):
                await self._persist(session)
        self._closing = True
        for timer in self._token_expiry.values():
            timer.cancel()
        self._token_expiry.clear()
        if self._scheduler is not None:
            self._scheduler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler
        # Left non-terminal on purpose: the next start marks them failed, which
        # is the truth -- the host stopped while they ran.
        for task in list(self._run_tasks.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for session in self._sessions.values():
            for task in session.running():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for agent in self._all_agents(session):
                await agent.aclose()
        # Terminals die WITH the host. Without this the shells outlive it:
        # measured, a child reparents to init and its own children survive, so
        # a host that has opened terminals over its life leaves a pile of
        # orphaned processes behind every time it stops.
        #
        # On SHUTDOWN only, never on connection close. VS Code drops a
        # connection deliberately and re-attaches to the same terminal URIs
        # (`reconnectTerminals` re-subscribes and never calls `createTerminal`)
        # -- disposing on disconnect would turn a routine reconnect into "all
        # your terminals died".
        for terminal in list(self._live_terminals.values()):
            if terminal.reaper is not None:
                terminal.reaper.cancel()
            with contextlib.suppress(Exception):
                await terminal.close()
        self._live_terminals.clear()
        # And the `!command` children, which are not in that map. Their own
        # `finally` normally kills them, but `_cancel_turn` pops the task from
        # `session.turns` before it finishes -- so the loop above never awaited
        # it, and a host that stopped in that window took the last chance to
        # reap the child with it.
        for process in list(self._oneshot_terminals.values()):
            with contextlib.suppress(Exception):
                await process.kill()
        self._oneshot_terminals.clear()
        for connection in list(self._connections):
            await connection.close()
        # Without this the last debounce window of a turn is lost -- which is
        # exactly the state a client is most likely to come back looking for.
        with contextlib.suppress(Exception):
            await self.store.aclose()
