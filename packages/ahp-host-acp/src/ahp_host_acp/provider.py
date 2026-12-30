"""The adapter: one ACP agent process per AHP session, one ACP session per chat.

Each session spawns the configured agent command (`openclaw acp`, or any
other ACP agent) and opens an ACP session in it for each of its chats -- the
default chat, and every chat a client creates (`HostsChats`) -- so each chat
is its own conversation. Per chat it translates:

- `session/prompt` <- a user turn, its attachments and attached chats as the
  agent's prompt blocks allow (:mod:`ahp_host_acp.prompts`); its streamed
  `session/update`s become the host's neutral `TurnSink` events (text,
  reasoning, tool calls, usage);
- `session/request_permission` -> the host's `confirm_tool_call`, with the
  agent's own options (:mod:`ahp_host_acp.permissions`);
- `elicitation/create` (a form) -> the host's `request_input`, one question
  per field (:mod:`ahp_host_acp.elicitation`);
- a stop -> `session/cancel` for that chat's session (`CancelsChats`).

Out of turn, through the session's `SessionPublisher`:

- the agent's config options and modes are the session's config, both ways
  (:mod:`ahp_host_acp.options`); the title the default chat's session
  reports (`session_info_update`) is the session's title; the files tool
  calls edit are the session's changeset (:mod:`ahp_host_acp.changes`);
- slash commands are offered as completions (:mod:`ahp_host_acp.commands`),
  and a plan is shown as a row per update (:mod:`ahp_host_acp.plan`).

What follows the chat and what stays the session's: a chat has its own ACP
session, model, commands, plan, usage and turns in flight. The session config
is one set of values for the whole session (AHP has no per-chat config), kept
in every chat's ACP session; the title comes from the default chat; the
changeset covers every chat's edits, since they are edits to the same files.

What this adapter cannot do is decide *which* calls need approval: the agent
asks, or it does not. See the README's Security section.

Models: an agent with a `model` session config option (opencode) is switched
with `session/set_config_option`; one that reports ACP session models (an API
ACP has since removed), with `session/set_model`. One that does neither
(OpenClaw's bridge) can be given a `model_command`, a prompt template such as
``/model {model} -s`` sent as its own turn whenever the picked model changes;
its reply is not shown.

Sessions are resumable: each chat's ACP session id is the resume state,
restored with `session/resume` (or `session/load`) when the agent offers it.

Client tools: the tools a session's clients publish (and the host's own
per-turn tools) reach the agent as one MCP server, `ahp_client`, which is the
stdio relay of :mod:`ahp_host_acp.client_tools`. Each call goes through
`TurnSink.run_client_tool`, so it runs in the client; its row is the one that
call publishes, and the agent's own row for it is dropped. Calls to these tools
are let through without asking (:func:`ahp_host_acp.permissions.relayed_answer`).
ACP has no request to change a live session's `mcpServers`, so the server is
fixed when the session is opened and only its tool *list* is dynamic: the relay
answers every `tools/list` from the current state and sends
`notifications/tools/list_changed` when it moves. An agent that caches its
tools and ignores `list_changed` keeps the set it first listed.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import re
import sys
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

from ahp_acp import (
    AcpClient,
    AcpConnection,
    AcpError,
    AgentExitedError,
    AgentMessageChunk,
    AgentThoughtChunk,
    AvailableCommandsUpdate,
    ConfigOptionUpdate,
    CurrentModeUpdate,
    MethodNotFoundError,
    PlanUpdate,
    SessionInfoUpdate,
    SessionUpdate,
    UsageUpdate,
)
from ahp_acp import ToolCall as AcpToolCall
from ahp_acp import ToolCallUpdate as AcpToolCallUpdate
from ahp_acp.connection import NotificationHandler, RequestHandler
from ahp_host import AhpError
from ahp_host.provider.base import (
    AgentInfo,
    AgentInfoChanged,
    AgentSessionContext,
    ChatContext,
    ClientRelayError,
    ClientToolCall,
    CompletionItem,
    CompletionRequest,
    ConfigRequest,
    ConfigResolution,
    ConfigValue,
    ForkedFrom,
    ModelInfo,
    NoRelayClientError,
    RelaysToClients,
    ReportsAgentMeta,
    ToolConfirmation,
    TurnSink,
    UserMessage,
)
from ahp_host.provider.policy import ToolPolicy
from ahp_host.provider.quota import QuotaSource
from ahp_host.provider.spawn import child_env

from ahp_host_acp import client_methods, client_tools, elicitation, permissions, prompts
from ahp_host_acp import commands as slash
from ahp_host_acp import plan as plans
from ahp_host_acp.catalogue import Catalogue
from ahp_host_acp.changes import Diff, SessionEdits, diffs_of
from ahp_host_acp.client_methods import ExtHandler
from ahp_host_acp.client_tools import RelayTool
from ahp_host_acp.mcp import McpServer
from ahp_host_acp.meta import (
    PERMISSION_REQUEST,
    PERMISSION_RESULT,
    PROMPT_RESULT,
    UPDATE_PREFIX,
    MetaFilter,
    screen,
)
from ahp_host_acp.options import AgentOptions, coerce, same
from ahp_host_acp.paths import directory_of
from ahp_host_acp.quota import AgyQuotaSource, HttpQuotaSource
from ahp_host_acp.roots import Roots, as_roots
from ahp_host_acp.shown import show_block
from ahp_host_acp.side_chat import SideChatMode, SideChatOrigin, SideChatSeed, render_preamble
from ahp_host_acp.tools import ToolCall, text_of

log = logging.getLogger(__name__)

PROTOCOL_VERSION: Final = 1
PROVIDER_ID: Final = "acp"
DEFAULT_DESCRIPTION: Final = "An Agent Client Protocol agent, running on this machine."
#: The file, in a host's (or a node agent's) state directory, that keeps what
#: the agent reported about itself: see :mod:`ahp_host_acp.catalogue`.
CATALOGUE_FILE: Final = "agent.json"
#: Closed chats' ACP session ids kept to drop their late updates, per agent process.
RETIRED_LIMIT: Final = 1024
_PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
#: How long a new turn waits for a stopped turn's prompt to wind down, so the
#: old turn's trailing updates never land in the new one.
SETTLE_TIMEOUT: Final = 15.0

#: `PermissionDenied`: what this host will not do (`ahp_protocol` error table).
PERMISSION_DENIED: Final = -32009
#: How long an answer to `AcpProvider.refresh_options` stands. A client resolves
#: the new-session form again on every value the user changes, and then creates
#: the session; one start of the agent should cover all of that.
REFRESH_SECONDS: Final = 15.0
#: How long the agent gets to start, open a session and close it for a refresh.
REFRESH_TIMEOUT: Final = 30.0

AgentChanged = Callable[[], Awaitable[None]]


def is_valid_provider_id(value: str) -> bool:
    """A provider id is how `createSession` names an agent; keep it plain."""
    return _PROVIDER_ID.fullmatch(value) is not None


class Connector(Protocol):
    async def __call__(
        self,
        command: Sequence[str],
        /,
        *,
        cwd: Path,
        env: Mapping[str, str] | None,
        inherit_env: bool = True,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
    ) -> AcpConnection: ...


@dataclass(frozen=True)
class AgentSpec:
    """How to start the agent, and how to talk to it about models."""

    command: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    #: A prompt that switches the agent's model, `{model}` standing for the
    #: picked id; used only when the agent has no ACP model support.
    model_command: str | None = None
    #: ACP session config options fixed on every session it opens, by id:
    #: OpenClaw's `thought_level`, for one. A client sees them, read-only.
    config_options: Mapping[str, str | bool] = field(default_factory=dict)
    #: MCP servers the agent is given on every session.
    mcp_servers: Sequence[McpServer] = ()
    #: A program and arguments the agent command is run behind, e.g. `docker run
    #: -i --rm -v {cwd}:{cwd} -w {cwd} img`: see `launch_argv`.
    launcher: tuple[str, ...] = ()
    #: Host variables (names or globs) the agent may inherit; `None` keeps the
    #: whole environment. See `ahp_host.provider.spawn.child_env`.
    env_allow: tuple[str, ...] | None = None
    #: The relay's command when it runs inside the container (the relay
    #: installed in the image); not resolved on the host. `None` runs this
    #: Python's `-m ahp_host_acp.relay`.
    relay_command: tuple[str, ...] | None = None
    #: The address the tool bridge listens on, one the container can reach;
    #: `None` is loopback.
    relay_host: str | None = None
    #: The host's tool policy, advisory for this agent: see `permissions`.
    policy: ToolPolicy | None = None
    #: Offer the agent `fs/*` and `terminal/*`, served by the host under the
    #: roots jail and `policy`: see :mod:`ahp_host_acp.client_methods`.
    client_methods: bool = False
    #: Tell the agent why a call was declined, as a text block on the chat's
    #: next prompt (ACP's outcome has no field for it).
    decline_feedback: bool = True
    #: Answers to the agent's extension requests (methods starting with `_`, such
    #: as `_vendor/workspace`), keyed by method name: see
    #: :class:`ahp_host_acp.client_methods.ExtRequestContext`. A `_` method with no
    #: handler is refused as not found. Python only, not a config-file key.
    ext_handlers: Mapping[str, ExtHandler] = field(default_factory=dict)
    #: Offer side chats (`multipleChats.sideChat`): see :mod:`ahp_host_acp.side_chat`.
    #: `None` (the default) advertises nothing and refuses a side chat.
    side_chat: SideChatMode | None = None
    #: Ask the agent for its options before a session is configured or created,
    #: instead of offering what it reported last: see `AcpProvider.refresh_options`.
    #: Off by default, since asking starts the agent and opens a session in it.
    refresh_options: bool = False
    #: Seconds a turn may run before the host gives up on it: it sends the agent
    #: `session/cancel` and ends the turn with an error that says so. The session
    #: stays usable for the next turn. One deadline covers the whole AHP turn,
    #: steering follow-ups included, counted from the first prompt's dispatch, so time
    #: spent waiting for a user's answer to a permission request counts too.
    #: `None` (the default) sets no deadline.
    turn_timeout: float | None = None
    #: The JSON-RPC method a steering message is sent to the agent with, while a
    #: turn runs: a request with `{"sessionId": <ACP session id>, "prompt": [<ACP
    #: content blocks>]}`. ACP has no standard steering method, so this names the
    #: agent's own. An error from the agent is shown on the turn and the message
    #: is not lost: it runs as the next turn. `None` (the default): a steering
    #: message is queued and sent as the next `session/prompt` when the turn ends.
    steer_method: str | None = None
    #: The JSON-RPC method that takes back a steering message already sent with
    #: `steer_method`, when a client removes it while the turn still runs: a
    #: request with `{"sessionId": <ACP session id>, "messageId": <id>}`. The
    #: agent answers `{"retracted": <bool>}`: `true` if it dropped the message and
    #: will not act on it, `false` if it already used it. Anything else, an error
    #: or no `steer_method` counts as not retracted. `None` (the default): a
    #: forwarded message cannot be taken back.
    retract_method: str | None = None
    #: Seconds a client's stop waits for the agent's answer. `None` (the default): a stop
    #: ends the turn at once, as for any provider. Set: the stop sends `session/cancel`, the
    #: turn stays running and relays the agent's updates (a tool call still running finishes
    #: on screen) until the agent answers the prompt `cancelled` (ACP: after in-flight work is
    #: aborted and its updates sent), then ends as cancelled. It also ends at `turn_timeout`
    #: or after this many seconds, whichever is first, without the answer; a late answer is
    #: waited for by the next turn.
    cancel_grace_s: float | None = None
    #: Method prefixes (each starting with `_`) of agent extension requests to relay to a
    #: client of the session when no `ext_handlers` entry answers them: see
    #: :meth:`AcpSession._relay_to_client`. The client opts in by advertising a matching
    #: prefix at initialize; with none the agent is answered "method not found", as before.
    #: Empty (the default): nothing is relayed.
    client_ext_prefixes: tuple[str, ...] = ()
    #: Pass a client's `_meta` to the agent: the ``createSession`` request's into
    #: `session/new`, the latest ``subscribe`` ``_meta`` of a client that may drive the session
    #: into `session/resume` / `session/load` when a restored session's agent is reopened, and
    #: a message's `_meta` into `session/prompt`. **A security decision:** a client can set
    #: any key, including ones the agent trusts, so it is off by default. Keys in the
    #: ``ahp-py/`` namespace are never passed. The embedder must strip or override whatever
    #: the agent reserves, with `meta_filter`. See :mod:`ahp_host_acp.meta`.
    forward_meta: bool = False
    #: ``(method, meta) -> meta``, called for each `_meta` this adapter passes on, with the ACP
    #: method (``session/new``, ``session/resume``, ``session/load``, ``session/prompt``) and a
    #: copy of the keys that survived. It returns what to pass on; an empty mapping drops all.
    #: A filter that raises passes nothing. Python only, not a config-file key.
    meta_filter: MetaFilter | None = None
    #: Keep the agent's `_meta` for its clients, on `tool_call` and `tool_call_update` (the tool
    #: call's `_meta`, merged across the call's updates), on `agent_message_chunk` and
    #: `agent_thought_chunk` (the `_meta` of the live `chat/delta` and `chat/reasoning` action:
    #: AHP's state has nowhere to keep it), and the `session/prompt` result's `_meta` (the
    #: `_meta` of `chat/turnComplete`; with steering follow-ups, a later result wins a clash).
    #: **A security decision:** it reaches every client of the chat, and clients render
    #: well-known `_meta` keys (a tool call's terminal, say), so a hostile agent could drive
    #: them. Off by default; keys in the ``ahp-py/`` namespace are never kept; `meta_filter` sees
    #: the rest, with the method ``session/update:<kind>`` or ``session/prompt:result``. Dropped
    #: for a sink that does not implement `ahp_host.provider.base.ReportsAgentMeta` (message
    #: and result `_meta` only; a tool call's goes wherever the sink takes it). Also the
    #: `_meta` of an agent's `session/request_permission` request, as the confirmation's
    #: `_meta` (the method ``session/request_permission``); and `forward_meta` also carries what
    #: the answering client sent with its decision into the response's `_meta` (the method
    #: ``session/request_permission:result``).
    forward_agent_meta: bool = False
    #: Forward `sessionUpdate` kinds this adapter does not translate, by prefix: an update whose
    #: kind starts with one of these is published to the chat's subscribers as the
    #: ``ahp-py/chat/agentUpdate`` action (``{turnId, update}``, the agent's object as it came),
    #: to clients that opted in with the ``ahp-py/agentUpdates`` capability only, and changes no
    #: state. The standard kinds this adapter translates (messages, thoughts, tool calls, plans,
    #: usage, options and the rest) are never forwarded this way; one it does not use
    #: (`notice`, say) is. Not part of a snapshot or a replay for a client that never opted in.
    #: Its own `_meta` is screened like the rest: dropped unless `forward_agent_meta` is on.
    #: Empty (the default): none.
    forward_update_prefixes: tuple[str, ...] = ()
    #: Optional account quota reader: ACP, Ollama, Copilot, or Antigravity.
    quota_source: str | None = None


def launch_argv(spec: AgentSpec, cwd: Path) -> tuple[str, ...]:
    """What to execute: the agent command, behind the launcher if there is one.

    In the launcher `{cwd}`, `{uid}` and `{gid}` are replaced (plain
    `str.replace`: other braces stay). The agent command follows unchanged; it
    is the launcher's (a container's), so only the launcher's program is looked
    up on the host's PATH.
    """
    if not spec.launcher:
        return spec.command
    words = []
    for word in spec.launcher:
        word = word.replace("{cwd}", str(cwd))
        if sys.platform != "win32":
            word = word.replace("{uid}", str(os.getuid())).replace("{gid}", str(os.getgid()))
        words.append(word)
    return (*words, *spec.command)


class _Chat:
    """One AHP chat's own ACP session, in its AHP session's agent process."""

    def __init__(
        self,
        uri: str,
        *,
        acp_session_id: str | None = None,
        model: str | None = None,
        turns: int | None = 0,
        seed: SideChatSeed | None = None,
    ) -> None:
        self.uri = uri
        #: A side chat's seed, until the prompt carrying it was delivered.
        self.seed = seed
        self.acp_session_id = acp_session_id
        #: The agent process this chat's session is open in; see
        #: `AcpSession._generation`. 0: none yet.
        self.generation = 0
        #: The model the user wants, and the one the agent was last switched to.
        self.model = model
        self.applied_model: str | None = None
        self.native_models = False
        #: What this session reported it can be configured with; `verified`
        #: says whether the current agent process has reported its values.
        self.options = AgentOptions()
        self.verified = False
        #: What has been sent to this session in the current process, per option.
        self.applied: dict[str, Any] = {}
        #: While non-zero, its values are not republished: they are about to
        #: be overwritten with the session's own.
        self.hold = 0
        self.config_lock = asyncio.Lock()
        #: Held for a whole turn: one turn at a time per chat.
        self.lock = asyncio.Lock()
        self.sink: TurnSink | None = None
        #: While true, updates are dropped: a model switch's reply, or history
        #: an agent replays on `session/load`.
        self.quiet = False
        self.calls: dict[str, ToolCall] = {}
        self.announced: set[str] = set()
        #: The host's own tools for the turn running now (`StructuredOutput`),
        #: offered through the relay beside the session's client tools.
        self.host_tools: tuple[RelayTool, ...] = ()
        #: ACP call ids that are relayed tool calls: `run_client_tool` shows
        #: those, so the agent's own row for one would be a duplicate.
        self.relayed: set[str] = set()
        #: The last diffs each running call showed: its final update may
        #: replace them with a plain result.
        self.diffs: dict[str, list[Diff]] = {}
        self.context_used: int | None = None
        self.context_size: int | None = None
        self.cost: Mapping[str, Any] | None = None
        self.inflight: asyncio.Task[Any] | None = None
        #: Set once the running turn was asked to stop (`request_stop`): the turn then
        #: waits for the agent's answer to the prompt instead of ending at once.
        self.stop_requested = asyncio.Event()
        #: The agent's slash commands, once this session reports them.
        self.commands: tuple[slash.Command, ...] | None = None
        self.plan: tuple[plans.Entry, ...] | None = None
        #: How many AHP turns this conversation has been given, so a fork can
        #: tell whether ACP's whole-session fork copies exactly the turns the
        #: forked chat shows. ``None``: not known (a lost or replaced agent
        #: session, a state saved before this was kept).
        self.turns = turns
        #: Why calls were declined since the last prompt (`permissions.decline_line`),
        #: sent as one text block on the next one: ACP's outcome has no reason field.
        self.declines: list[str] = []
        #: True from the moment a turn starts until the one instant its queue of
        #: follow-ups is found empty (no `await` between): a steer arriving later is
        #: refused, and the host runs it as the next turn.
        self.accepting_steers = False
        #: Steering messages taken without `steer_method`, sent as `session/prompt`
        #: one after another once the turn in flight has ended.
        self.queued_steers: list[UserMessage] = []
        #: Tasks answering the agent's relayed extension requests of this chat, so a
        #: cancel, a timeout or a close stops waiting for a client that will answer too late.
        self.relays: set[asyncio.Task[Any]] = set()
        #: Those of them stopped on purpose: the agent is answered an error, not left waiting.
        self.stopped_relays: set[asyncio.Task[Any]] = set()

    @classmethod
    def restored(cls, uri: str, state: Mapping[str, Any], model: str | None) -> _Chat:
        session_id, saved_model, turns = (
            state.get("acpSessionId"),
            state.get("model"),
            state.get("turns"),
        )
        return cls(
            uri,
            acp_session_id=session_id if isinstance(session_id, str) else None,
            model=saved_model if isinstance(saved_model, str) else model,
            turns=turns if isinstance(turns, int) and not isinstance(turns, bool) else None,
            seed=SideChatSeed.restored(state.get("sideSeed")),
        )

    def state(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        if self.acp_session_id:
            state["acpSessionId"] = self.acp_session_id
        if self.model:
            state["model"] = self.model
        if self.turns is not None:
            state["turns"] = self.turns
        if self.seed is not None:
            state["sideSeed"] = self.seed.state()
        return state

    @property
    def model_option(self) -> str | None:
        """The id of the agent's model config option (`category: "model"`), if any."""
        option = self.options.model_option
        return option.id if option is not None else None


async def _nothing() -> None:
    return None


class AcpSession:
    def __init__(
        self,
        context: AgentSessionContext,
        *,
        roots: Path | Roots,
        spec: AgentSpec,
        connect: Connector,
        default_model: str | None = None,
        acp_session_id: str | None = None,
        directory: Path | None = None,
        catalogue: Catalogue | None = None,
        config_properties: Mapping[str, Mapping[str, Any]] | None = None,
        on_agent_changed: AgentChanged | None = None,
        turns: int | None = 0,
        chats: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.context = context
        self._roots = as_roots(roots)
        self._spec = spec
        self._connect = connect
        #: Set on resume: the folder the session was started in.
        self.directory = directory
        self._default = _Chat(
            context.chat_uri,
            acp_session_id=acp_session_id,
            model=context.model or default_model,
            turns=turns,
        )
        self._chats: dict[str, _Chat] = {context.chat_uri: self._default}
        #: Restored chats' saved state, until `chat_opened` announces them.
        self._saved_chats: dict[str, Mapping[str, Any]] = {
            uri: state for uri, state in (chats or {}).items() if isinstance(state, Mapping)
        }
        #: The client of the latest agent process, kept (closed) after it is
        #: dropped for the capabilities it reported; `_conn` is its live connection.
        self._agent: AcpClient | None = None
        self._conn: AcpConnection | None = None
        #: Counts agent processes: a chat whose `generation` differs has no
        #: session open in the current one.
        self._generation = 0
        self._process_lock = asyncio.Lock()
        #: One session opened at a time, so an update for a session id not
        #: known yet can only belong to `_opening`.
        self._open_lock = asyncio.Lock()
        self._opening: _Chat | None = None
        #: The ACP session ids of closed chats: their late updates are dropped,
        #: never taken for `_opening`'s. An ordered set, oldest first, at most
        #: `RETIRED_LIMIT`, and only for the agent process that made the ids.
        self._retired: dict[str, None] = {}
        self._catalogue = catalogue if catalogue is not None else Catalogue()
        self._on_agent_changed = on_agent_changed or _nothing
        creator = (
            [{"clientId": context.active_client_id, "tools": list(context.client_tools)}]
            if context.active_client_id is not None
            else []
        )
        self._client_tools = client_tools.offered(creator)
        self._methods = client_methods.ClientMethods(
            roots=self._roots,
            policy=spec.policy,
            env_allow=spec.env_allow,
            cwd=lambda: self.directory or self._roots.primary,
            publisher=lambda: self.context.publisher,
        )
        self._bridge = client_tools.ToolBridge(
            self._relay_tools,
            self._relay_call,
            host=spec.relay_host,
            relay_command=spec.relay_command,
        )

        # -- session config ----------------------------------------------------
        #: The session's config values, for the properties its schema has --
        #: the provider's schema at creation, or the restored state's keys.
        #: A mirror of the session's state: at creation the host keeps the
        #: client's value for any property the schema has, read-only and
        #: invalid ones included, so they are taken as given here too, and a
        #: value the agent does not end up with is corrected from its report.
        if config_properties is not None:
            self._properties = set(config_properties)
            self._config: dict[str, Any] = {
                key: prop["default"] for key, prop in config_properties.items() if "default" in prop
            }
            self._config.update(
                (key, value) for key, value in context.config.items() if key in config_properties
            )
        else:
            self._properties = set(context.config)
            self._config = dict(context.config)

        self._title: str | None = None
        self._edits = SessionEdits(self._roots)
        #: A forked session's copied transcript, until the agent holds it: the
        #: fork's ACP session reopened, or it given as context (`fork_from`).
        self._seed: ForkedFrom | None = (
            context.fork if context.fork is not None and context.fork.turns else None
        )
        if self._seed is not None:
            self._default.turns = None  # until the fork is made

    # -- the default chat, as callers have always seen it -------------------------

    @property
    def acp_session_id(self) -> str | None:
        """The default chat's ACP session id."""
        return self._default.acp_session_id

    @property
    def model(self) -> str | None:
        return self._default.model

    @model.setter
    def model(self, value: str | None) -> None:
        self._default.model = value

    @property
    def commands(self) -> tuple[slash.Command, ...] | None:
        """The default chat's slash commands, once its agent session reports them."""
        return self._default.commands

    def hosts(self, chat_uri: str) -> bool:
        """Whether *chat_uri* is one of this session's chats."""
        return chat_uri in self._chats or chat_uri in self._saved_chats

    def commands_for(self, chat_uri: str) -> tuple[slash.Command, ...] | None:
        """*chat_uri*'s commands, else the default chat's."""
        chat = self._chats.get(chat_uri)
        if chat is not None and chat.commands is not None:
            return chat.commands
        return self._default.commands

    # -- lifecycle -----------------------------------------------------------

    def working_directory(self) -> Path:
        """The session's directory, which must lie inside a served folder."""
        if self.directory is not None:
            resolved = self.directory.resolve()
            if not self._roots.contains(resolved):
                raise PermissionError(f"{resolved} is outside this host's folders")
            return resolved
        for uri in self.context.working_directories:
            real = self._roots.real_path(uri)
            if real is not None:
                return real
            path = directory_of(uri)
            if path is not None:
                raise PermissionError(f"{path.resolve()} is outside this host's folders")
        return self._roots.primary

    async def _ensure_process(self) -> AcpConnection:
        """The agent process, started and initialized if it is not running."""
        async with self._process_lock:
            if self._conn is not None and not self._conn.closed:
                return self._conn
            if self._conn is not None:
                await self._drop_connection(self._conn)
            cwd = self.working_directory()
            self.directory = cwd
            await self._bridge.start()
            spec = self._spec
            env = dict(spec.env) if spec.env_allow is None else child_env(spec.env_allow, spec.env)

            async def connect(
                on_notification: NotificationHandler, on_request: RequestHandler
            ) -> AcpConnection:
                return await self._connect(
                    launch_argv(spec, cwd),
                    cwd=cwd,
                    env=env,
                    inherit_env=spec.env_allow is None,
                    on_notification=on_notification,
                    on_request=on_request,
                )

            agent = AcpClient(
                connection_factory=connect,
                client_info={"name": "ahp-host-acp", "version": _version()},
                # Client filesystem and terminal only when the spec serves
                # them (`client_methods`, behind the jail and the policy);
                # otherwise the agent works with its own tools.
                client_capabilities={
                    "fs": {
                        "readTextFile": spec.client_methods,
                        "writeTextFile": spec.client_methods,
                    },
                    "terminal": spec.client_methods,
                    "elicitation": elicitation.CAPABILITIES,
                },
                on_update=self._on_update,
                on_permission=self._request_permission,
                on_request=self._on_request,
                on_elicitation=self._elicit,
                protocol_version=PROTOCOL_VERSION,
            )
            await agent.connect()
            try:
                await agent.initialize()
            except BaseException:
                await agent.aclose()
                raise
            conn = agent.connection
            self._agent = agent
            self._generation += 1
            self._conn = conn
        if self._catalogue.remember_capabilities(self._capabilities):
            await self._on_agent_changed()  # whether it can fork may have changed
        return conn

    async def _ensure(self, chat: _Chat) -> AcpConnection:
        """The agent process, with *chat*'s session open in it."""
        conn = await self._ensure_process()
        if chat.generation == self._generation:
            return conn
        async with self._open_lock:
            if chat.generation != self._generation:
                chat.hold += 1
                try:
                    chat.applied = {}
                    chat.verified = False
                    await self._open(conn, chat)
                    chat.generation = self._generation
                    await self._sync_config(conn, chat)
                finally:
                    chat.hold -= 1
        await self._publish_config(chat)
        return conn

    @property
    def _capabilities(self) -> Mapping[str, Any]:
        """What the latest agent process reported at `initialize`."""
        return self._agent.agent_capabilities if self._agent is not None else {}

    def _session_capability(self, name: str) -> bool:
        return self._agent is not None and self._agent.supports(name)

    def _forwarded(self, method: str, meta: Any) -> dict[str, Any] | None:
        """A client's `_meta` as it may go to the agent in *method* (:mod:`ahp_host_acp.meta`)."""
        return screen(method, meta, self._spec.forward_meta, self._spec.meta_filter)

    def _mcp_servers(self) -> list[dict[str, Any]]:
        servers = (server.to_acp(self._capabilities) for server in self._spec.mcp_servers)
        return [server for server in servers if server is not None]

    def _base(self, chat: _Chat | None) -> dict[str, Any]:
        """The parameters every session request shares.

        The relay is last, after the configured servers. A request with no
        chat (a fork for another session) has none: that session's own
        process gives its chat one when it reopens the fork.
        """
        servers = self._mcp_servers()
        if chat is not None:
            relay = self._bridge.server(chat.uri).to_acp(self._capabilities)
            if relay is not None:
                servers.append(relay)
        return {"cwd": str(self.directory), "mcpServers": servers}

    async def _open(self, conn: AcpConnection, chat: _Chat) -> None:
        """Open *chat*'s session in this process: reattach it, or start one."""
        base = self._base(chat)
        self._opening = chat
        try:
            if chat.acp_session_id is not None:
                if await self._reattach(conn, chat, base):
                    if chat is self._default:
                        self._seed = None  # the fork: the agent has the conversation
                    return
                log.warning(
                    "could not reopen ACP session %s; starting a new one", chat.acp_session_id
                )
                # The chat shows turns the new session never saw.
                chat.turns = None
            # The create request's `_meta` belongs to the chat the session was created with;
            # a side chat's own seed wins a clash.
            created = (
                self._forwarded("session/new", self.context.meta)
                if chat is self._default and self.context.resume_state is None
                else None
            )
            seeded = chat.seed.meta if chat.seed is not None else None
            meta = {**(created or {}), **(seeded or {})}
            if meta:
                base["_meta"] = meta
            result = _mapping(await conn.request("session/new", base))
            session_id = result.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise AcpError(message="the agent's session/new returned no sessionId")
            chat.acp_session_id = session_id
        finally:
            self._opening = None
        self._note_session(chat, result)
        self._catalogue.remember_new_session(result)
        await self._on_agent_changed()
        chat.applied_model = None

    async def _reattach(self, conn: AcpConnection, chat: _Chat, base: Mapping[str, Any]) -> bool:
        params = {**base, "sessionId": chat.acp_session_id}
        method = "session/resume" if self._session_capability("resume") else "session/load"
        # A restored session's latest `_meta` from a client that may drive it, not the
        # create request's, which a restart no longer has.
        opened = (
            self._forwarded(method, self.context.meta)
            if self.context.resume_state is not None
            else None
        )
        if opened:
            params["_meta"] = opened
        try:
            if self._session_capability("resume"):
                result = await conn.request("session/resume", params)
            elif self._session_capability("load"):
                # `session/load` replays the conversation as updates; the
                # client already shows it, so the replay is not published.
                chat.quiet = True
                try:
                    result = await conn.request("session/load", params)
                finally:
                    chat.quiet = False
            else:
                return False
        except AcpError as exc:
            log.warning("reopening ACP session %s failed: %s", chat.acp_session_id, exc)
            return False
        self._note_session(chat, _mapping(result))
        # The agent's own model may have survived, but not provably: switch again.
        chat.applied_model = None
        return True

    def _note_session(self, chat: _Chat, result: Mapping[str, Any]) -> None:
        """What a session/new, resume, load or fork answer says about configuration.

        Newer agents (opencode) offer the model as a session config option of
        category `model`; older ones report `models` for `session/set_model`.
        An answer that says neither (some agents' `session/resume`) keeps what
        was known about the options' shape, but not about their values: this
        agent process has not said what they are.
        """
        if "models" in result:
            chat.native_models = bool(_mapping(result.get("models")).get("availableModels"))
        chat.options.note(result)
        if _reports_options(result):
            chat.verified = True

    async def _drop_connection(self, conn: AcpConnection | None) -> None:
        """Close *conn*, the agent process a caller used, if it is still the current one.

        Another chat may have started the next process since *conn* died; a
        late clean-up of the old one must not stop that.
        """
        if conn is None or conn is not self._conn:
            return
        self._conn = None
        # The next process names its own sessions, and may reuse these ids.
        self._retired.clear()
        await self._methods.aclose()
        try:
            if self._agent is not None:
                await self._agent.aclose()
            else:
                await conn.aclose()
        except Exception:  # a dying agent must not fail session disposal
            log.exception("closing the ACP agent failed")

    async def aclose(self) -> None:
        for chat in list(self._chats.values()):
            self._stop_relays(chat)
            if chat.sink is not None:
                await self._drop_queued_steers(chat, chat.sink)
        conn = self._conn
        await self._drop_connection(conn)
        if conn is None:  # otherwise the drop closed them
            await self._methods.aclose()
        await self._bridge.aclose()

    # -- client tools ------------------------------------------------------------

    def _relay_tools(self, key: str) -> tuple[RelayTool, ...]:
        """The tools the relay for chat *key* offers now."""
        chat = self._chats.get(key)
        return client_tools.merged(chat.host_tools if chat else (), self._client_tools)

    async def _relay_call(
        self, key: str, tool: RelayTool, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """One relayed call: the client (or the host) runs it, in the chat's turn."""
        chat = self._chats.get(key)
        sink = chat.sink if chat else None
        if sink is None:
            return client_tools.error("No turn is running to ask the client in.")
        try:
            result = await sink.run_client_tool(
                ClientToolCall(
                    call_id=f"relay-{uuid.uuid4().hex}",
                    name=tool.published,
                    client_id=tool.client_id,
                    tool_input=arguments,
                    display_name=tool.title,
                )
            )
        except LookupError as exc:
            return client_tools.error(str(exc))
        return client_tools.mcp_result(result)

    async def active_clients_changed(self, clients: Sequence[Mapping[str, Any]]) -> None:
        """`FollowsActiveClients`: the tools on offer are the clients' as they now are."""
        offered = client_tools.offered(clients)
        if offered != self._client_tools:
            self._client_tools = offered
            self._bridge.tools_changed()

    def _live(self, chat: _Chat) -> AcpConnection | None:
        """The connection *chat*'s session is open on, if it is open now."""
        conn = self._conn
        if conn is None or conn.closed or chat.acp_session_id is None:
            return None
        return conn if chat.generation == self._generation else None

    async def _cancel(self, chat: _Chat) -> None:
        self._stop_relays(chat)  # stop waiting on a client; its late answer is ignored
        # ACP: on cancel the client answers every pending permission request
        # with `cancelled`. `AcpClient.cancel` settles them first, so the agent
        # sees that before it winds the turn down, and the user's open question
        # is withdrawn.
        agent, session_id = self._agent, chat.acp_session_id
        if agent is None or session_id is None:
            return
        if self._live(chat) is None:
            agent.settle_permissions(session_id)
            return
        try:
            await agent.cancel(session_id)
        except AcpError:
            log.debug("session/cancel did not reach the agent", exc_info=True)

    async def cancel(self, reason: str | None = None) -> None:
        """Every chat's turn: the whole session is being stopped."""
        for chat in list(self._chats.values()):
            await self._cancel(chat)

    async def request_stop(self, chat_uri: str, reason: str | None = None) -> bool:
        """`FinishesCancelledTurns`: send `session/cancel` and keep the turn running.

        ACP has the agent finish or abort its in-flight work, send the updates
        for it, and only then answer the `session/prompt` with `cancelled`; the
        turn relays everything until that answer (at most `AgentSpec.cancel_grace_s`, or the
        turn's own deadline if sooner). ``False`` when `cancel_grace_s` is unset or no prompt
        is in flight.
        """
        chat = self._chats.get(chat_uri)
        inflight = chat.inflight if chat is not None else None
        if (
            self._spec.cancel_grace_s is None
            or chat is None
            or chat.sink is None
            or self._live(chat) is None
            or inflight is None
            or inflight.done()
        ):
            return False
        chat.stop_requested.set()
        await self._cancel(chat)
        return True

    async def cancel_chat(self, chat_uri: str, reason: str | None = None) -> None:
        """`CancelsChats`: stop one chat's turn; the others keep going."""
        chat = self._chats.get(chat_uri)
        if chat is not None:
            await self._cancel(chat)

    # -- chats -----------------------------------------------------------------

    def _chat_for(self, chat_uri: str | None) -> _Chat:
        """The chat a turn is for. One never announced gets a session of its own."""
        if chat_uri is None:
            return self._default
        chat = self._chats.get(chat_uri)
        if chat is None:
            saved = self._saved_chats.pop(chat_uri, None)
            chat = (
                _Chat.restored(chat_uri, saved, self._default.model)
                if saved is not None
                else _Chat(chat_uri, model=self._default.model)
            )
            self._chats[chat_uri] = chat
        return chat

    async def chat_opened(self, context: ChatContext) -> None:
        """`HostsChats`: a chat beyond the default one, with its own ACP session.

        A new chat's session starts with its first turn, as the default chat's
        does. A restored one picks up the session it had. A fork is made at
        once, with ACP's `session/fork`, since the conversation it copies is
        the source's as it is now.
        """
        uri = context.chat_uri
        if uri in self._chats:
            return
        saved = self._saved_chats.pop(uri, None)
        side = context.origin_kind == "sideChat"
        if side and saved is None and self._spec.side_chat is None:
            # Not advertised unless opted in: ACP has no way to give a session
            # context that is not part of its own conversation.
            raise AhpError(PERMISSION_DENIED, "this agent cannot open side chats")
        if saved is not None:
            self._chats[uri] = _Chat.restored(uri, saved, self._default.model)
            return
        chat = _Chat(uri, model=self._default.model)
        if side:
            chat.seed = await self._side_chat_seed(context)
        elif context.fork is not None:
            await self._fork(chat, context.fork)
        self._chats[uri] = chat

    async def _side_chat_seed(self, context: ChatContext) -> SideChatSeed | None:
        origin = context.origin or {}
        source = context.side_chat
        source_uri = source.chat_uri if source is not None else origin.get("chat")
        source_uri = source_uri if isinstance(source_uri, str) else None
        selection = origin.get("selection")
        known = self._chats.get(source_uri) if source_uri is not None else None
        turn_id = source.turn_id if source is not None else origin.get("turnId")
        seed = await self.side_chat_seed(
            SideChatOrigin(
                chat_uri=source_uri,
                acp_session_id=known.acp_session_id if known is not None else None,
                turn_id=turn_id if isinstance(turn_id, str) else None,
                selection=selection if isinstance(selection, Mapping) else None,
                turns=tuple(source.turns) if source is not None else (),
            )
        )
        return seed if seed is not None and (seed.meta or seed.preamble) else None

    async def side_chat_seed(self, origin: SideChatOrigin) -> SideChatSeed | None:
        """How to seed a side chat's ACP session; override to do it your way.

        Called once, as the side chat opens (`AgentSpec.side_chat` is set). The
        default is the built-in preamble (:func:`~ahp_host_acp.side_chat.render_preamble`)
        when the mode asks for it. Return ``None`` to seed nothing.
        """
        mode = self._spec.side_chat
        if mode is None or not mode.preamble:
            return None
        return SideChatSeed(preamble=render_preamble(origin, mode.max_chars))

    async def _fork(self, chat: _Chat, fork: ForkedFrom) -> None:
        """Give *chat* a fork of its source chat's ACP session."""
        source, result = await self._forked(fork, into=chat)
        chat.acp_session_id = str(result["sessionId"])
        chat.generation = self._generation
        chat.model, chat.applied_model = source.model, source.applied_model
        chat.native_models = source.native_models
        chat.turns = len(fork.turns)
        self._note_session(chat, result)

    async def _forked(
        self,
        fork: ForkedFrom,
        *,
        into: _Chat | None = None,
        cwd: Path | None = None,
    ) -> tuple[_Chat, Mapping[str, Any]]:
        """`session/fork` of the chat *fork* names, in this session's agent process.

        ACP's `session/fork` (unstable, `sessionCapabilities.fork`) copies the
        source session whole: it takes no turn to branch at. An AHP fork
        copies the source chat through one turn -- so it is made only when
        that turn is the last one the source's agent session has seen, and
        the source is not mid-turn. Anything else would leave the agent
        remembering turns the fork does not show.

        *into* is the chat that will hold the fork here; without one the fork
        is for another AHP session (*cwd* its folder), whose own agent process
        must then reopen it -- so the agent must also offer `session/resume`
        or `session/load`.
        """
        source = self._chats.get(fork.chat_uri or self._default.uri)
        if source is None:
            raise AhpError(PERMISSION_DENIED, "the chat to fork is not this agent's")
        if source.lock.locked() or source.turns is None or source.turns != len(fork.turns):
            raise AhpError(
                PERMISSION_DENIED,
                "this agent forks a whole conversation, so a chat can only be forked "
                "at its latest turn, and not while it is answering",
            )
        async with source.lock:
            conn = await self._ensure(source)
            if not self._session_capability("fork"):
                raise AhpError(PERMISSION_DENIED, "this agent cannot fork a session")
            if into is None and not (
                self._session_capability("resume") or self._session_capability("load")
            ):
                raise AhpError(PERMISSION_DENIED, "this agent cannot reopen a forked session")
            base = self._base(into)
            if cwd is not None:
                base["cwd"] = str(cwd)
            async with self._open_lock:
                # Without a chat here, an update for the fork's id is dropped.
                self._opening = into
                try:
                    result = _mapping(
                        await conn.request(
                            "session/fork", {**base, "sessionId": source.acp_session_id}
                        )
                    )
                finally:
                    self._opening = None
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AcpError(message="the agent's session/fork returned no sessionId")
        return source, result

    async def fork_out(self, fork: ForkedFrom, cwd: Path) -> str | None:
        """A fork of one of this session's chats, for a new session in *cwd*.

        The ACP session id of the fork, for the new session to reopen in its
        own agent process; ``None`` (logged) when this agent or this chat
        cannot be forked honestly.
        """
        try:
            _, result = await self._forked(fork, cwd=cwd)
        except (AhpError, AcpError, OSError, PermissionError) as exc:
            log.info("session fork from %s not made: %s", fork.session_uri, exc)
            return None
        return str(result["sessionId"])

    async def fork_from(self, source: AcpSession | None, fork: ForkedFrom) -> None:
        """`createSession.fork`: start as a fork of *source*'s conversation.

        With an agent that can fork (`session/fork`, then `session/resume` or
        `session/load` here) under the same rule as a chat fork, the default
        chat's ACP session is the fork. Otherwise -- a source that is not this
        agent's, or not running, or not at its latest turn -- the session
        starts fresh, and its first message carries the copied transcript as
        context, with a system notification saying so: the agent then knows
        what the user sees, and the user knows how. That context is not kept
        across a host restart before the first message.
        """
        if source is None:
            log.info("session fork from %s: no running session of this agent", fork.session_uri)
            return
        try:
            cwd = self.working_directory()
        except PermissionError:
            return
        session_id = await source.fork_out(fork, cwd)
        if session_id is not None:
            self._default.acp_session_id = session_id
            self._default.turns = len(fork.turns)

    async def chat_closed(self, chat_uri: str) -> None:
        """`HostsChats`: the chat is gone. Its ACP session is closed, if the
        agent can (`session/close`), and otherwise left to the agent."""
        self._saved_chats.pop(chat_uri, None)
        chat = self._chats.get(chat_uri)
        if chat is None or chat is self._default:
            return
        del self._chats[chat_uri]
        self._bridge.revoke(chat_uri)
        if chat.acp_session_id is not None:
            self._retire(chat.acp_session_id)
        conn = self._live(chat)
        if conn is None:
            return
        try:
            if self._session_capability("close"):
                await conn.request("session/close", {"sessionId": chat.acp_session_id})
            elif chat.lock.locked():
                await conn.notify("session/cancel", {"sessionId": chat.acp_session_id})
        except AcpError as exc:
            log.debug("closing ACP session %s: %s", chat.acp_session_id, exc)

    def resume_state(self) -> dict[str, Any] | None:
        """What `resume_state_of` returns: the default chat's session at the
        top level (as before chats had their own), every other chat's under
        `chats`."""
        state: dict[str, Any] = {}
        if self._default.acp_session_id:
            state["acpSessionId"] = self._default.acp_session_id
        chats: dict[str, Any] = dict(self._saved_chats)
        for uri, chat in self._chats.items():
            if chat is not self._default and (chat.acp_session_id or chat.seed is not None):
                chats[uri] = chat.state()
        if not state and not chats:
            return None
        if self.directory is not None:
            state["cwd"] = str(self.directory)
        if self._default.model:
            state["model"] = self._default.model
        if self._default.turns is not None:
            state["turns"] = self._default.turns
        if chats:
            state["chats"] = chats
        return state

    # -- session config --------------------------------------------------------

    def _wanted(self) -> dict[str, Any]:
        """What each option should be: the config file's, else the session's."""
        pinned = self._spec.config_options
        wanted = {key: value for key, value in self._config.items() if key not in pinned}
        wanted.update(pinned)
        return wanted

    async def _sync_config(self, conn: AcpConnection, chat: _Chat) -> None:
        """Set every option *chat*'s session does not already have as wanted.

        Each value is sent once per agent process: a refusal is logged and not
        retried every turn, and an option the agent later changes itself is
        not changed back. A refused or ignored change is then undone in the
        session's state by :meth:`_publish_config`, from what the agent
        reports.
        """
        async with chat.config_lock:
            chat.hold += 1
            try:
                for key, value in self._wanted().items():
                    option = chat.options.get(key)
                    value = coerce(option, value) if option is not None else value
                    if chat.verified and option is not None and same(option.current, value):
                        chat.applied[key] = value
                        continue
                    if key in chat.applied and same(chat.applied[key], value):
                        continue
                    chat.applied[key] = value
                    method, params = chat.options.request_for(key, value)
                    try:
                        result = await conn.request(
                            method, {"sessionId": chat.acp_session_id, **params}
                        )
                    except AgentExitedError:
                        raise
                    except AcpError as exc:
                        log.warning("the agent refused %s=%s: %s", key, value, exc)
                        continue
                    answer = _mapping(result)
                    chat.options.note(answer)
                    if _reports_options(answer):
                        chat.verified = True
                    else:
                        chat.options.assume(key, value)
            finally:
                chat.hold -= 1
        await self._publish_config(chat)

    async def _publish_config(self, chat: _Chat) -> None:
        """Tell clients the values *chat*'s agent session reports, where they
        differ from the session's. The agent is what is actually in force.

        Only for an option the chat's session was given the value it should
        have: one that has not caught up with a change yet (another chat's,
        applied to it on its next turn) is not in force anywhere a client is
        looking, and publishing it would undo that change.
        """
        if chat.hold or not chat.verified:
            return
        wanted = self._wanted()
        changed: dict[str, Any] = {}
        for key in self._properties:
            option = chat.options.get(key)
            if option is None or option.current is None:
                continue
            if key not in wanted or key not in chat.applied:
                continue
            if not same(chat.applied[key], coerce(option, wanted[key])):
                continue
            reported = option.current
            if key not in self._config or not same(self._config[key], reported):
                changed[key] = reported
        if not changed:
            return
        self._config.update(changed)
        publisher = self.context.publisher
        if publisher is not None:
            await publisher.config_changed(changed)

    async def config_changed(self, values: Mapping[str, Any]) -> None:
        """`ReconfiguresSessions`: a client changed a `sessionMutable` property.

        Applied straight away to every chat whose agent session is open (ACP
        lets a mode change mid-turn); to the others when they next start.
        """
        for key, value in values.items():
            if key in self._properties and key not in self._spec.config_options:
                self._config[key] = value
        for chat in list(self._chats.values()):
            conn = self._live(chat)
            if conn is None:
                continue
            try:
                await self._sync_config(conn, chat)
            except AcpError as exc:
                log.warning("could not reconfigure ACP session %s: %s", chat.acp_session_id, exc)

    # -- agent -> client -------------------------------------------------------

    def _retire(self, session_id: str) -> None:
        """Drop *session_id*'s late updates; forget the oldest past `RETIRED_LIMIT`."""
        self._retired[session_id] = None
        while len(self._retired) > RETIRED_LIMIT:
            del self._retired[next(iter(self._retired))]

    def _chat_of(self, session_id: Any) -> _Chat | None:
        if isinstance(session_id, str):
            for chat in self._chats.values():
                if chat.acp_session_id == session_id:
                    return chat
            # One session is opened at a time: an update for a session this
            # process has just created, before its id is known, is that one's;
            # a closed chat's is no one's.
            if self._opening is not None and session_id not in self._retired:
                return self._opening
        return None

    async def _on_update(self, event: SessionUpdate) -> None:
        chat = self._chat_of(event.session_id)
        if chat is None:
            return
        # Session state first: it is true whether or not a turn is running,
        # and a `session/load` replay brings it up to date too.
        if isinstance(event, UsageUpdate):
            await self._on_usage(chat, event)
            return
        if isinstance(event, ConfigOptionUpdate | CurrentModeUpdate):
            chat.options.note_update(event.raw)
            if isinstance(event, ConfigOptionUpdate):
                chat.verified = True
            await self._publish_config(chat)
            return
        if isinstance(event, AvailableCommandsUpdate):
            chat.commands = slash.parse_commands(event.commands)
            self._catalogue.remember_commands(event.commands)
            return
        if isinstance(event, SessionInfoUpdate):
            # The session is named after its default chat's conversation; a
            # replayed title is history, not a rename.
            if chat is self._default and not chat.quiet:
                await self._on_title(event)
            return
        if isinstance(event, PlanUpdate):
            await self._on_plan(chat, event)
            return
        sink = chat.sink
        if sink is None or chat.quiet:
            return
        if isinstance(event, AgentMessageChunk):
            text = _text_block(event.content)
            if text:
                meta = self._from_agent(event.raw, event.meta)
                if meta and isinstance(sink, ReportsAgentMeta):
                    await sink.text_delta(text, meta=meta)
                else:
                    await sink.text_delta(text)
            elif not await show_block(_mapping(event.content), sink):
                log.debug(
                    "ignoring a %s block in the agent's message",
                    _mapping(event.content).get("type"),
                )
        elif isinstance(event, AgentThoughtChunk):
            # The sink times live reasoning runs; history replayed by `session/load` has no timing.
            text = _text_block(event.content)
            if text:
                meta = self._from_agent(event.raw, event.meta)
                if meta and isinstance(sink, ReportsAgentMeta):
                    await sink.reasoning_delta(text, meta=meta)
                else:
                    await sink.reasoning_delta(text)
        elif isinstance(event, AcpToolCall | AcpToolCallUpdate):
            await self._on_tool_call(chat, event.raw, sink)
        elif self._forwards(event.raw) and isinstance(sink, ReportsAgentMeta):
            update = {k: v for k, v in event.raw.items() if k != "_meta"}
            if meta := self._from_agent(event.raw, event.raw.get("_meta")):
                update["_meta"] = meta
            await sink.agent_update(update)
        else:
            # A kind this provider has no use for, a user-message replay, or an
            # update missing a field its kind requires.
            log.debug("ignoring session update %s", getattr(event, "kind", type(event).__name__))

    def _meta_kwarg(
        self, call: ToolCall, sink: TurnSink, kind: str = "tool_call"
    ) -> dict[str, Any]:
        """``{"meta": ...}`` for a sink call if *call*'s `_meta` may go on, else ``{}``.

        A keyword only when there is something to pass, and only for a sink that implements
        `ReportsAgentMeta`: a sink written before this had no such keyword. *kind* is the
        update kind the filter sees.
        """
        if not isinstance(sink, ReportsAgentMeta):
            return {}
        screened = screen(
            f"{UPDATE_PREFIX}{kind}",
            call.meta,
            self._spec.forward_agent_meta,
            self._spec.meta_filter,
        )
        return {"meta": screened} if screened else {}

    def _forwards(self, update: Mapping[str, Any]) -> bool:
        """Whether *update*'s kind is one `AgentSpec.forward_update_prefixes` asks to forward."""
        kind = update.get("sessionUpdate")
        return (
            isinstance(kind, str)
            and bool(kind)
            and kind.startswith(self._spec.forward_update_prefixes)
        )

    def _from_agent(self, update: Mapping[str, Any], meta: Any) -> dict[str, Any] | None:
        """An agent update's `_meta` as it may go to clients: see :mod:`ahp_host_acp.meta`."""
        kind = update.get("sessionUpdate")
        return screen(
            f"{UPDATE_PREFIX}{kind}", meta, self._spec.forward_agent_meta, self._spec.meta_filter
        )

    async def _on_usage(self, chat: _Chat, update: UsageUpdate) -> None:
        """`usage_update`: tokens in context, the window's size, and the cost.

        `used` is the latest model call's prompt size; the last one seen in a
        turn is published as the turn's `inputTokens` (clients read that as the
        most recent model call), see :meth:`_report_usage`. `size` and `cost`
        ride on the turn's usage `_meta`, and `size` is remembered as the
        model's context window for the picker.
        """
        chat.context_used = update.used
        if update.size > 0:
            chat.context_size = update.size
            self._catalogue.remember_context_window(_current_model(chat), update.size)
            await self._on_agent_changed()
        cost = update.cost
        if cost is not None and isinstance(cost.get("amount"), int | float):
            chat.cost = dict(cost)

    async def _on_title(self, update: SessionInfoUpdate) -> None:
        """`session_info_update.title` renames the session.

        A null title ("set to null to clear") is not passed on: AHP has no
        untitled state to go back to, and the session keeps the name it has.
        """
        title = update.title
        publisher = self.context.publisher
        if title is None or not title.strip() or title == self._title:
            return
        self._title = title
        if publisher is not None:
            await publisher.title_changed(title)

    async def _on_plan(self, chat: _Chat, update: PlanUpdate) -> None:
        """A plan update: one finished "Update plan" row. See :mod:`ahp_host_acp.plan`."""
        entries = plans.parse_plan(update.entries)
        if entries == chat.plan:
            return  # resent unchanged
        chat.plan = entries
        sink = chat.sink
        if sink is None or chat.quiet:
            return
        call_id = f"acp-plan-{uuid.uuid4().hex[:12]}"
        await sink.tool_call_started(
            call_id,
            plans.TOOL_NAME,
            {"entries": update.entries},
            display_name=plans.DISPLAY_NAME,
        )
        await sink.tool_call_completed(
            call_id,
            {"content": [{"type": "text", "text": plans.markdown(entries)}]},
            success=True,
            past_tense_message=f"Updated the plan: {plans.progress(entries)}",
        )
        working = plans.current(entries)
        publisher = self.context.publisher
        if working is not None and publisher is not None:
            # After the row: the host clears the activity when a call completes.
            await publisher.activity_changed(working)

    def _is_relayed(self, chat: _Chat, update: Mapping[str, Any]) -> bool:
        """Whether the agent's tool call is one of the relay's tools.

        The title, the kind and the raw input all have to fit (see
        `client_tools.looks_relayed`): only then is the call let through
        without asking, so a disguised local call is asked about as usual.
        """
        return client_tools.looks_relayed(update, self._relay_tools(chat.uri))

    async def _on_tool_call(self, chat: _Chat, update: Mapping[str, Any], sink: TurnSink) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        if call_id in chat.relayed:
            return
        if self._is_relayed(chat, update):
            chat.relayed.add(call_id)  # `run_client_tool` publishes this call's row
            return
        call = chat.calls.setdefault(call_id, ToolCall(call_id))
        before = call.progress_line()
        before_meta = dict(call.meta)
        call.merge(update)
        announced = call_id in chat.announced
        kind = str(update.get("sessionUpdate") or "tool_call_update")
        await self._announce(chat, call, sink, kind)
        if call.finished:
            await self._complete(chat, call, sink, kind)
            return
        if "content" in update:
            self._note_diffs(chat, call)
        if call.progress_line() != before:
            await sink.tool_call_delta(
                call_id,
                invocation_message=call.progress_line(),
                **self._meta_kwarg(call, sink, kind),
            )
        elif (
            announced and call.meta != before_meta and (extra := self._meta_kwarg(call, sink, kind))
        ):
            # Only its `_meta` moved: publish the call's merged `_meta` with the line it has.
            await sink.tool_call_delta(call_id, invocation_message=call.progress_line(), **extra)
        if "content" in update and call.content:
            terminals = await self._terminals_of(chat, call, sink)
            await sink.tool_call_output(call_id, text_of(call.content, terminals=terminals))

    async def _announce(
        self, chat: _Chat, call: ToolCall, sink: TurnSink, kind: str = "tool_call"
    ) -> None:
        if call.call_id in chat.announced:
            return
        chat.announced.add(call.call_id)
        extra = self._meta_kwarg(call, sink, kind)
        await sink.tool_call_started(
            call.call_id, call.name, call.raw_input, display_name=call.display_name, **extra
        )
        await sink.tool_call_delta(call.call_id, invocation_message=call.progress_line(), **extra)

    async def _complete(
        self, chat: _Chat, call: ToolCall, sink: TurnSink, kind: str = "tool_call_update"
    ) -> None:
        """Finish a call. A completed edit's result carries a `fileEdit` per
        file -- the diff a client renders in the row -- in place of the text
        summary of the same diff."""
        if chat.calls.pop(call.call_id, None) is None:
            return
        diffs = diffs_of(call.content) or chat.diffs.pop(call.call_id, [])
        chat.diffs.pop(call.call_id, None)
        edits: list[dict[str, Any]] = []
        shown: set[str] = set()
        changed = False
        if diffs and call.status == "completed":
            made, changed = self._edits.completed(diffs, self.directory)
            for diff, change in made:
                try:
                    edits.append(dict(await sink.file_edit(change)))
                except Exception:  # the text summary stays in its place
                    log.exception("could not store the edit to %s", change.uri)
                else:
                    shown.add(diff.path)
        elif diffs:
            self._edits.abandoned(diffs, self.directory)
        notice = [{"type": "text", "text": call.notice}] if call.notice else []
        terminals = await self._terminals_of(chat, call, sink)
        # Only when the agent's raw output carried one: a sink written before 1.1.0 has no keyword.
        extra: dict[str, Any] = (
            {"result_metadata": call.result_metadata} if call.result_metadata is not None else {}
        )
        # Only to a sink that takes it: its `tool_call_completed` has the keyword.
        if meta := self._meta_kwarg(call, sink, kind):
            extra.update(meta)
        await sink.tool_call_completed(
            call.call_id,
            {
                "content": [
                    *notice,
                    *text_of(call.content, shown=shown, terminals=terminals),
                    *edits,
                ]
            },
            success=call.status != "failed",
            past_tense_message=call.past_tense(),
            **extra,
        )
        if changed:
            await self._publish_changes()

    async def _terminals_of(
        self, chat: _Chat, call: ToolCall, sink: TurnSink
    ) -> dict[str, dict[str, Any]]:
        """The AHP terminals for the host-run commands a call's content references.

        Only terminals this chat's own ACP session created (`ClientMethods.show`).
        """
        if not self._spec.client_methods:
            return {}
        shown: dict[str, dict[str, Any]] = {}
        for item in call.content:
            terminal_id = item.get("terminalId") if item.get("type") == "terminal" else None
            if not isinstance(terminal_id, str) or terminal_id in shown:
                continue
            content = await self._methods.show(
                terminal_id,
                session_id=chat.acp_session_id,
                chat=chat.uri,
                sink=sink,
                tool_call_id=call.call_id,
            )
            if content is not None:
                shown[terminal_id] = content
        return shown

    def _note_diffs(self, chat: _Chat, call: ToolCall) -> None:
        """A running call shows diffs: remember them, and the files before it runs."""
        diffs = diffs_of(call.content)
        if diffs:
            chat.diffs[call.call_id] = diffs
            self._edits.announced(diffs, self.directory)

    async def _publish_changes(self) -> None:
        publisher = self.context.publisher
        if publisher is None:
            return
        try:
            await publisher.changes_published(self._edits.changeset, self._edits.changes())
        except Exception:  # the edit happened; failing to show it must not fail the turn
            log.exception("publishing the session's changes failed")

    async def _on_request(self, method: str, params: Any) -> Any:
        if self._spec.client_methods and method in client_methods.METHODS:
            chat = self._chat_of(_mapping(params).get("sessionId"))
            return await self._methods.handle(
                method, _mapping(params), chat.sink if chat is not None else None
            )
        if method.startswith("_") and (handler := self._spec.ext_handlers.get(method)) is not None:
            return await self._methods.handle_ext(handler, method, _mapping(params))
        if method.startswith("_") and any(
            method.startswith(p) for p in self._spec.client_ext_prefixes
        ):
            return await self._relay_to_client(method, _mapping(params))
        # fs/*, terminal/* were not offered in clientCapabilities.
        raise MethodNotFoundError(method)

    async def _relay_to_client(self, method: str, params: Mapping[str, Any]) -> Any:
        """Ask a client of the session to answer the agent's extension request.

        The host chooses the client (`ahp_host.provider.base.RelaysToClients`): one that
        advertised a matching prefix, may drive the session, and is the session's active
        client or the owner's most recently connected one. Its result goes to the agent as is;
        its error keeps its code and message. The agent's params go to the client unchanged (its ACP
        `sessionId` included). A cancel, a timeout or a close of the chat stops waiting for
        the client, and a late answer is dropped. No such client, or a host that cannot
        relay, is "method not found", as for any unhandled `_` method.
        """
        publisher = self.context.publisher
        if not isinstance(publisher, RelaysToClients):
            raise MethodNotFoundError(method)
        chat = self._chat_of(params.get("sessionId"))
        task = asyncio.current_task()
        if chat is not None and task is not None:
            chat.relays.add(task)
        try:
            return await publisher.relay_to_client(method, params)
        except NoRelayClientError:
            raise MethodNotFoundError(method) from None
        except ClientRelayError as error:
            raise AcpError(error.message, error.code, error.data) from None
        except asyncio.CancelledError:
            if chat is not None and task in chat.stopped_relays:
                raise AcpError("The request was cancelled with its turn.", -32800) from None
            raise
        finally:
            if chat is not None and task is not None:
                chat.relays.discard(task)
                chat.stopped_relays.discard(task)

    async def _request_permission(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Put the agent's question, and its own choices, to the user.

        The policy is :mod:`ahp_host_acp.permissions`: the user picks from the
        agent's options, *always* ones included, and nothing is ever picked
        for them. A call that shows a diff is previewed (`edits`), so the
        change can be read before it is allowed.
        """
        chat = self._chat_of(params.get("sessionId"))
        sink = chat.sink if chat is not None else None
        if chat is None or sink is None:
            return permissions.CANCELLED
        update = _mapping(params.get("toolCall"))
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return permissions.CANCELLED
        offered = permissions.acp_options(params.get("options"))
        # Judged on the call as merged so far, not on the request alone: an
        # agent may ask with only the id of a call it announced in full, and a
        # call with no kind gets the one its input shows (`ToolCall.merge`).
        call = chat.calls.setdefault(call_id, ToolCall(call_id))
        call.merge(update)
        judged = call.as_update()
        ask_anyway = False
        if self._spec.policy is not None:
            decision = self._spec.policy.decide(
                permissions.tool_request(
                    judged,
                    cwd=self.directory or self._roots.primary,
                    roots=tuple(self._roots.paths),
                )
            )
            if decision.action == "deny":
                reason = decision.reason or "denied by policy"
                log.info("tool call %s denied by policy: %s", call_id, reason)
                # The user sees why: under the call's name now, and in its
                # result when it ends (the agent's failure, or the turn's end).
                call.notice = reason
                if self._spec.decline_feedback:
                    chat.declines.append(
                        permissions.decline_line(call.title.strip() or call.name, reason)
                    )
                await self._announce(chat, call, sink)
                await sink.tool_call_delta(call_id, invocation_message=reason)
                return permissions.rejected_answer(offered)
            ask_anyway = decision.action == "ask"
        if (
            not ask_anyway
            and self._is_relayed(chat, judged)
            and (answer := permissions.relayed_answer(offered))
        ):
            # A client's (or the host's) own tool: its owner decides, and
            # `run_client_tool` shows the call. See `permissions.relayed_answer`.
            if call_id not in chat.announced:
                chat.calls.pop(call_id, None)
            chat.relayed.add(call_id)
            return answer
        self._note_diffs(chat, call)
        await self._announce(chat, call, sink)
        try:
            outcome = await sink.confirm_tool_call(
                ToolConfirmation(
                    call_id=call_id,
                    name=call.name,
                    display_name=call.display_name,
                    invocation_message=call.approval_line(),
                    tool_input=call.raw_input,
                    confirmation_title=call.title or None,
                    options=permissions.confirmation_options(offered),
                    edits=self._edits.preview(diffs_of(call.content), self.directory),
                    read_only=permissions.read_only_hint(call.kind),
                    # The kind is the agent's word, not the host's: see the field.
                    read_only_from_agent=True,
                    locations=tuple(
                        loc["path"] for loc in call.locations if isinstance(loc.get("path"), str)
                    ),
                    policy_asked=ask_anyway,
                    meta=self._request_meta(sink, params.get("_meta")),
                )
            )
        except asyncio.CancelledError:
            if chat.stop_requested.is_set():
                # A stop keeps the turn running until the agent answers, so the
                # question is withdrawn now rather than when the turn ends.
                with contextlib.suppress(Exception):
                    await sink.tool_call_confirmed(call_id, approved=False)
            return permissions.CANCELLED  # cancelled, or the turn ended while the prompt was open
        if self._spec.decline_feedback and not outcome.approved:
            declined_why = outcome.reason_message
            suggestion = getattr(outcome.user_suggestion, "text", None)
            if isinstance(suggestion, str) and suggestion:
                declined_why = (
                    f"{declined_why} (suggested instead: {suggestion})"
                    if declined_why
                    else f"(suggested instead: {suggestion})"
                )
            if declined_why:
                chat.declines.append(
                    permissions.decline_line(call.title.strip() or call.name, declined_why)
                )
        answered = permissions.answer(offered, outcome)
        meta = self._forwarded(PERMISSION_RESULT, outcome.meta)
        if meta and answered is not permissions.CANCELLED:
            answered = {**answered, "_meta": meta}
        return answered

    def _request_meta(self, sink: TurnSink, meta: Any) -> dict[str, Any] | None:
        """An agent's permission-request `_meta` as it may go to clients, else ``None``.

        Only a sink that implements `ReportsAgentMeta` gets it: a wrapper sink that masks what a
        provider reports must not be handed keys it cannot screen.
        """
        if not isinstance(sink, ReportsAgentMeta):
            return None
        return screen(
            PERMISSION_REQUEST, meta, self._spec.forward_agent_meta, self._spec.meta_filter
        )

    async def _elicit(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Put the agent's form (`elicitation/create`) to the user and wait.

        Asked in the chat whose turn is running; with no turn there is no one
        to ask, and the agent is told ``cancel``. The mapping, and why a form
        that cannot be shown whole is not shown at all, is
        :mod:`ahp_host_acp.elicitation`.
        """
        chat = self._chat_of(params.get("sessionId"))
        sink = chat.sink if chat is not None else None
        if chat is None or sink is None:
            return dict(elicitation.CANCEL)
        request = elicitation.input_request(params)
        if request is None:
            log.info("elicitation not shown: not a form this host can render")
            return dict(elicitation.CANCEL)
        try:
            outcome = await sink.request_input(request)
        except asyncio.CancelledError:
            return dict(elicitation.CANCEL)  # the turn ended while the form was open
        return elicitation.response(params, outcome)

    # -- turns ---------------------------------------------------------------

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        chat = self._chat_for(message.chat_uri)
        async with chat.lock:
            await self._settle(chat)
            if message.model is not None:
                chat.model = message.model.id
            used: AcpConnection | None = None
            try:
                used = await self._ensure_process()
                conn = used = await self._ensure(chat)
                await self._sync_config(conn, chat)
                await self._apply_model(conn, chat)
            except PermissionError as error:
                await sink.turn_failed(str(error), error_type="agent.workingDirectory")
                return
            except (AcpError, OSError) as error:
                if isinstance(error, AgentExitedError):
                    await self._drop_connection(used)
                await sink.turn_failed(f"Could not start the agent: {error}", "acp.start")
                return
            chat.sink = sink
            chat.stop_requested.clear()
            chat.accepting_steers = True
            chat.calls.clear()
            chat.announced.clear()
            chat.diffs.clear()
            chat.relayed.clear()
            # A follow-up inside one AHP turn is not a turn: the fork rule
            # compares turn counts with what the chat shows.
            if chat.turns is not None and not message.continues_turn:
                chat.turns += 1
            tools = client_tools.host_relay_tools(message.host_tools)
            if tools != chat.host_tools:
                chat.host_tools = tools
                self._bridge.tools_changed(chat.uri)
            # One deadline for the whole AHP turn, follow-ups included.
            deadline = (
                asyncio.get_running_loop().time() + self._spec.turn_timeout
                if self._spec.turn_timeout is not None
                else None
            )
            try:
                ok = await self._run_turn(conn, chat, message, sink, deadline)
                # Follow-ups taken as steering are further prompts of the same AHP turn.
                # The queue is read and acceptance closed with no `await` between.
                # A stop that raced the prompt's `end_turn` must not start another prompt:
                # nobody would cancel it. The rest is reported dropped below.
                while ok and chat.queued_steers and not chat.stop_requested.is_set():
                    follow = dataclasses.replace(chat.queued_steers.pop(0), continues_turn=True)
                    ok = await self._run_turn(conn, chat, follow, sink, deadline)
                chat.accepting_steers = False
                await self._drop_queued_steers(chat, sink)
            finally:
                chat.accepting_steers = False
                # A cancelled turn task or a closing session ends up here with the queue
                # still full: say so rather than lose the messages silently.
                await self._drop_queued_steers(chat, sink)
                chat.sink = None
                self._methods.turn_ended(chat.acp_session_id)
                if chat.host_tools:
                    chat.host_tools = ()
                    self._bridge.tools_changed(chat.uri)

    @staticmethod
    def _stop_relays(chat: _Chat) -> None:
        for relay in list(chat.relays):
            chat.stopped_relays.add(relay)
            relay.cancel()

    async def _drop_queued_steers(self, chat: _Chat, sink: TurnSink) -> None:
        """Tell the chat that follow-ups taken as steering will not be sent, and forget them."""
        dropped, chat.queued_steers = chat.queued_steers, []
        if not dropped:
            return
        try:
            await sink.system_notification(
                f"The turn did not finish, so {len(dropped)} queued steering "
                "message(s) were not sent to the agent."
            )
        except Exception:  # the sink may be gone with the turn
            log.debug("could not report dropped steering messages", exc_info=True)

    async def steer(
        self, chat_uri: str, message: UserMessage, *, message_id: str | None = None
    ) -> bool:
        """`SteersTurns`: take a message into the turn running on *chat_uri*.

        With `AgentSpec.steer_method` the message goes to the agent now, as that
        request, with *message_id* (the pending entry's id) as `messageId` when
        there is one. Without it the message is queued and sent as the next
        `session/prompt` when the turn ends (a follow-up, not an interruption).
        ``False`` (no turn running, the turn is ending, the agent refused or the
        agent process is gone) leaves the message with the host, which runs it as
        the next turn. A message acknowledged right as the turn ends is a race the
        turn can lose: queued, it is dropped with a notice if the turn did not end
        normally; with `steer_method`, the agent may have taken it after its last
        answer.
        """
        chat = self._chats.get(chat_uri)
        sink = chat.sink if chat is not None else None
        if chat is None or sink is None or not chat.accepting_steers:
            return False
        method = self._spec.steer_method
        if method is None:
            chat.queued_steers.append(message)
            return True
        conn = self._live(chat)
        if conn is None:
            return False
        builder = prompts.PromptBuilder(
            self._roots, _mapping(self._capabilities.get("promptCapabilities"))
        )
        try:
            blocks = builder.blocks(message)
        except prompts.AttachmentRefusedError as error:
            await sink.system_notification(f"{error} The message was not sent as steering.")
            return False
        params: dict[str, Any] = {"sessionId": chat.acp_session_id, "prompt": blocks}
        if message_id is not None:
            params["messageId"] = message_id
        try:
            await conn.request(method, params)
        except AcpError as error:
            log.debug("the agent refused a steering message", exc_info=True)
            await sink.system_notification(
                f"The agent did not take a steering message ({error}); "
                "it will run as the next turn instead."
            )
            return False
        return True

    async def unsteer(self, chat_uri: str, message_id: str) -> bool:
        """`RetractsSteering`: ask the agent to drop a steering message it was sent.

        Sends `AgentSpec.retract_method` with `{"sessionId", "messageId"}` and
        answers whether the agent's result says `{"retracted": true}`. ``False``
        when there is no `retract_method`, no turn is running on *chat_uri*, the
        agent process is gone, the agent errors or answers anything else.
        """
        method = self._spec.retract_method
        chat = self._chats.get(chat_uri)
        if method is None or chat is None or chat.sink is None:
            return False
        conn = self._live(chat)
        if conn is None:
            return False
        try:
            result = await conn.request(
                method, {"sessionId": chat.acp_session_id, "messageId": message_id}
            )
        except AcpError:
            log.debug("the agent refused to retract a steering message", exc_info=True)
            return False
        return _mapping(result).get("retracted") is True

    def offers_host_tools(self) -> bool:
        """`ReturnsStructuredOutput`: every session has the relay (ACP requires stdio MCP)."""
        return True

    async def _settle(self, chat: _Chat) -> None:
        inflight, chat.inflight = chat.inflight, None
        if inflight is not None and not inflight.done():
            await asyncio.wait({inflight}, timeout=SETTLE_TIMEOUT)

    async def _prompt(
        self,
        conn: AcpConnection,
        chat: _Chat,
        blocks: Sequence[Mapping[str, Any]],
        *,
        meta: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        """One `session/prompt`, shielded: a stopped turn lets it finish in the background."""
        params: dict[str, Any] = {"sessionId": chat.acp_session_id, "prompt": list(blocks)}
        if meta:
            params["_meta"] = dict(meta)
        task = asyncio.create_task(conn.request("session/prompt", params))
        chat.inflight = task
        task.add_done_callback(_consume)
        return _mapping(await asyncio.shield(task))

    async def _prompt_by(
        self,
        conn: AcpConnection,
        chat: _Chat,
        blocks: Sequence[Mapping[str, Any]],
        meta: Mapping[str, Any] | None,
        deadline: float | None,
    ) -> Mapping[str, Any]:
        """`_prompt`, or `_TurnDeadlineError` when *deadline* (a loop time) passes first.

        The deadline is this timer's alone: an error out of the request itself is the
        request's. A prompt that finished by the deadline is used, not cancelled.
        Once the turn was asked to stop (`request_stop`) the wait goes on for the
        agent's answer, for at most `cancel_grace_s` (or until *deadline* if sooner),
        and `_StopTimeoutError` says it did not come.
        """
        loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(self._prompt(conn, chat, blocks, meta=meta))
        stop = asyncio.ensure_future(chat.stop_requested.wait())
        remaining = None if deadline is None else max(0.0, deadline - loop.time())
        try:
            await asyncio.wait({task, stop}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not task.done() and stop.done():
                limit = loop.time() + (self._spec.cancel_grace_s or 0.0)
                if deadline is not None:
                    limit = min(limit, deadline)
                await asyncio.wait({task}, timeout=max(0.0, limit - loop.time()))
                if not task.done():
                    task.cancel()  # only this wait: the shielded request stays in flight
                    raise _StopTimeoutError
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            stop.cancel()
        if not task.done():
            task.cancel()  # only this wait: the shielded request stays in flight
            raise _TurnDeadlineError
        return task.result()

    async def _apply_model(self, conn: AcpConnection, chat: _Chat) -> None:
        wanted = chat.model
        if not wanted or wanted == chat.applied_model:
            return
        if chat.model_option is not None:
            result = await conn.request(
                "session/set_config_option",
                {"sessionId": chat.acp_session_id, "configId": chat.model_option, "value": wanted},
            )
            answer = _mapping(result)
            chat.options.note(answer)
            if _reports_options(answer):
                chat.verified = True
        elif chat.native_models:
            await conn.request(
                "session/set_model", {"sessionId": chat.acp_session_id, "modelId": wanted}
            )
        elif self._spec.model_command:
            chat.quiet = True
            try:
                result = await self._prompt(
                    conn, chat, [prompts.text(self._spec.model_command.format(model=wanted))]
                )
            finally:
                chat.quiet = False
            log.info(
                "switched session %s to %s (%s)",
                chat.acp_session_id,
                wanted,
                result.get("stopReason"),
            )
        chat.applied_model = wanted

    async def _run_turn(
        self,
        conn: AcpConnection,
        chat: _Chat,
        message: UserMessage,
        sink: TurnSink,
        deadline: float | None = None,
    ) -> bool:
        """One prompt. True when the agent ended it normally (`end_turn`)."""
        chat.context_used = None
        builder = prompts.PromptBuilder(
            self._roots, _mapping(self._capabilities.get("promptCapabilities"))
        )
        try:
            blocks = builder.blocks(message)
        except prompts.AttachmentRefusedError as error:
            # Said to the person who attached it, never a silent drop.
            await sink.turn_failed(str(error), error_type="acp.attachment")
            return False
        seed, self._seed = (self._seed, None) if chat is self._default else (None, self._seed)
        if seed is not None:
            # After the message, like any other context: the message comes first.
            blocks.insert(
                1,
                prompts.chat_block(
                    seed.chat_uri or seed.session_uri,
                    "The conversation this session was forked from",
                    seed.turns,
                    builder.embedded,
                ),
            )
            await sink.system_notification(
                "This agent could not take the forked conversation over itself, so the "
                "earlier turns were given to it as context with this message."
            )
        # The reasons go out with this prompt and are dropped only once it was delivered:
        # an agent that dies on the prompt never read them, so the retry carries them again.
        # Declines made during this turn are appended after them, for the next prompt.
        side, chat.seed = chat.seed, None
        if side is not None and side.preamble:
            blocks.insert(0, prompts.text(side.preamble))
        sent_declines = len(chat.declines)
        if sent_declines:
            # Last, so the agent's first text block stays the user's message.
            blocks.append({"type": "text", "text": "\n".join(chat.declines)})
        try:
            sent = {
                **(self._forwarded("session/prompt", message.raw.get("_meta")) or {}),
                **(side.meta if side is not None and side.meta else {}),
            }
            result = await self._prompt_by(conn, chat, blocks, sent or None, deadline)
        except _TurnDeadlineError:
            # The prompt is still in flight and the agent has it. Cancelling settles
            # the open permission requests and asks the agent to wind down; the next
            # turn waits for the prompt to return (`_settle`).
            del chat.declines[:sent_declines]
            await self._cancel(chat)
            await self._close_open_calls(chat, sink)
            await sink.turn_failed(
                f"The turn took longer than {_seconds(self._spec.turn_timeout)} and was "
                "cancelled (turn_timeout).",
                error_type="acp.turnTimeout",
            )
            return False
        except _StopTimeoutError:
            # Asked to stop and the agent never answered in time: the turn ends as stopped
            # (the host ends it as cancelled); a late answer is waited for by `_settle`.
            del chat.declines[:sent_declines]
            log.info("the agent did not answer session/cancel within the stop timeout")
            await self._close_open_calls(chat, sink)
            return False
        except asyncio.CancelledError:
            # The prompt was in flight (the agent has it); a cancel does not resend it.
            del chat.declines[:sent_declines]
            await self._cancel(chat)
            raise
        except AgentExitedError as error:
            chat.seed = side or chat.seed  # the agent may never have read it
            await self._close_open_calls(chat, sink)
            await self._drop_connection(conn)
            chat.turns = None  # whether the agent kept this turn is anyone's guess
            await sink.turn_failed(str(error), error_type="acp.agentExited")
            return False
        except AcpError as error:
            await self._close_open_calls(chat, sink)
            await sink.turn_failed(str(error), error_type=f"acp.{error.code}")
            return False
        del chat.declines[:sent_declines]
        await self._close_open_calls(chat, sink)
        result_meta = screen(
            PROMPT_RESULT,
            result.get("_meta"),
            self._spec.forward_agent_meta,
            self._spec.meta_filter,
        )
        if result_meta and isinstance(sink, ReportsAgentMeta):
            sink.turn_result_meta(result_meta)
        await self._report_usage(chat, result, sink)
        stop = result.get("stopReason")
        if stop in ("end_turn", None):
            return True
        if stop == "cancelled":
            return False
        reasons = {
            "max_tokens": "The agent hit its output token limit.",
            "max_turn_requests": "The agent hit its limit of model requests for one turn.",
            "refusal": "The agent refused to continue.",
        }
        await sink.turn_failed(reasons.get(str(stop), f"The agent stopped: {stop}"), f"acp.{stop}")
        return False

    async def _close_open_calls(self, chat: _Chat, sink: TurnSink) -> None:
        """A call the agent never finished is shown as failed, not left spinning."""
        for call in list(chat.calls.values()):
            if call.call_id in chat.announced:
                call.status = "failed"
                await self._complete(chat, call, sink)
        chat.calls.clear()

    async def _report_usage(self, chat: _Chat, result: Mapping[str, Any], sink: TurnSink) -> None:
        """The turn's usage, with ACP's context window and cost in `_meta`.

        AHP's `UsageInfo` has token counts and a model, and `_meta` for
        "additional provider-specific metadata"; no well-known key exists for
        a context window or a cost. So ACP's own `UsageUpdate` goes there under
        one key, `acpUsage` (`used`, `size`, `cost: {amount, currency}`),
        verbatim, where a client that knows ACP can read it and none can
        mistake it for something the spec defines. When the turn has no
        `inputTokens` and the context size stands in for it, `acpUsage` says so
        (`inputGauge: true`): the figure is how full the context is, not what the
        turn consumed, and a reader that sums usage (a budget) must not count it.

        `inputTokens` is the most recent model call, which clients read as the
        context-window meter: the last `usage_update.used` of the turn when one
        arrived. ACP's turn usage sums every round, so that sum goes to
        `_meta.turnTokenTotals` (`[{model, inputTokens, cachedTokens,
        outputTokens}]`) and is `inputTokens` only for an agent that sends no
        `usage_update`.

        The cache reads beside `inputTokens` are the same call's: ACP reports
        them only for the turn, so beside the latest call's input there are
        none, and the turn's go with the turn's input, capped at it: a reader
        takes the pair as a share of that input. `turnTokenTotals` keeps the
        turn's sums as the agent reported them, uncapped, since an agent may
        count cache reads apart from its input (the reference agent does).
        """
        usage = _mapping(result.get("usage"))
        turn_input = usage.get("inputTokens")
        input_tokens = turn_input
        # With no per-turn usage the agent's context size is a gauge, not a count.
        gauge = chat.context_used is not None and not isinstance(turn_input, int)
        output_tokens = usage.get("outputTokens")
        turn_cached = usage.get("cachedReadTokens")
        cached = None
        if isinstance(turn_cached, int) and isinstance(turn_input, int):
            cached = min(turn_cached, turn_input)
        if chat.context_used is not None:
            input_tokens = chat.context_used
            cached = None
        acp_usage: dict[str, Any] = {}
        for key, value in (
            ("used", chat.context_used),
            ("size", chat.context_size),
            ("cost", chat.cost),
        ):
            if value is not None:
                acp_usage[key] = value
        if gauge:
            acp_usage["inputGauge"] = True
        if input_tokens is None and not isinstance(output_tokens, int) and not acp_usage:
            return
        meta: dict[str, Any] = {}
        if acp_usage:
            meta["acpUsage"] = acp_usage
        if isinstance(turn_input, int) or isinstance(output_tokens, int):
            meta["turnTokenTotals"] = [
                {
                    "model": _current_model(chat) or "",
                    "inputTokens": turn_input if isinstance(turn_input, int) else 0,
                    "cachedTokens": turn_cached if isinstance(turn_cached, int) else 0,
                    "outputTokens": output_tokens if isinstance(output_tokens, int) else 0,
                }
            ]
        await sink.usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens if isinstance(output_tokens, int) else None,
            cache_read_tokens=cached if isinstance(cached, int) else None,
            model=chat.applied_model,
            meta=meta or None,
        )


class _StopTimeoutError(Exception):
    """A stopped turn's wait for the agent's answer ran out (`cancel_grace_s`)."""


class _TurnDeadlineError(Exception):
    """The turn's deadline (`AgentSpec.turn_timeout`) passed with the prompt still in flight."""


def _seconds(value: float | None) -> str:
    """A timeout in plain words: "30 seconds", "1.5 seconds", "1 second"."""
    number = f"{value:g}" if value is not None else "?"
    return f"{number} second" + ("" if number == "1" else "s")


def _current_model(chat: _Chat) -> str | None:
    if chat.applied_model:
        return chat.applied_model
    option = chat.options.model_option
    return option.current if option is not None and isinstance(option.current, str) else None


class AcpProvider:
    """One host, one provider: an ACP agent command, rooted at the served folders."""

    #: `DeclaresCompletionTriggers`: the agent's slash commands open on `/`.
    completion_trigger_characters: Final = (slash.TRIGGER,)
    #: The session type to create; a subclass of `AcpSession` here can override
    #: hooks such as `AcpSession.side_chat_seed`.
    session_class: type[AcpSession] = AcpSession

    def __init__(
        self,
        roots: Path | Roots,
        spec: AgentSpec,
        *,
        display_name: str = "ACP agent",
        description: str = DEFAULT_DESCRIPTION,
        models: Sequence[ModelInfo] = (),
        provider_id: str = PROVIDER_ID,
        connect: Connector | None = None,
        catalogue_file: Path | None = None,
    ) -> None:
        if not is_valid_provider_id(provider_id):
            raise ValueError(f"invalid provider id: {provider_id!r}")
        if not spec.command:
            raise ValueError("an agent command is required")
        self.provider_id = provider_id
        self.roots = as_roots(roots)
        self.spec = spec
        self._display_name = display_name
        self._description = description
        self._configured_models = tuple(models)
        self._connect: Connector = connect or AcpConnection.spawn
        #: What the agent said about itself last time; see `catalogue`.
        self.catalogue = Catalogue(catalogue_file)
        self._info = self._describe()
        self._agent_updates: AgentInfoChanged | None = None
        self._sessions: weakref.WeakSet[AcpSession] = weakref.WeakSet()
        self._refresh_lock = asyncio.Lock()
        self._refreshed: float | None = None
        if spec.quota_source == "acp":
            self.quota_source: QuotaSource | None = self
        elif spec.quota_source in ("ollama", "copilot", "agy"):
            env = (
                {**os.environ, **spec.env}
                if spec.env_allow is None
                else child_env(spec.env_allow, spec.env)
            )
            if spec.quota_source == "agy":
                if spec.launcher:
                    raise ValueError("agy quota requires a local agent, without a launcher")
                self.quota_source = AgyQuotaSource(spec.command[0], self.roots.primary, env)
            else:
                self.quota_source = HttpQuotaSource(spec.quota_source, env)
        else:
            self.quota_source = None

    @property
    def agent(self) -> AgentInfo:
        return self._info

    async def read_quota(self) -> Mapping[str, Any]:
        """Ask the ACP agent for account quota without opening a session."""
        spec, cwd = self.spec, self.roots.primary
        env = dict(spec.env) if spec.env_allow is None else child_env(spec.env_allow, spec.env)

        async def connect(
            on_notification: NotificationHandler, on_request: RequestHandler
        ) -> AcpConnection:
            return await self._connect(
                launch_argv(spec, cwd),
                cwd=cwd,
                env=env,
                inherit_env=spec.env_allow is None,
                on_notification=on_notification,
                on_request=on_request,
            )

        async def ignore(update: SessionUpdate) -> None:
            return None

        async def refuse(params: Mapping[str, Any]) -> dict[str, Any]:
            return {"outcome": "cancelled"}

        agent = AcpClient(
            connection_factory=connect,
            client_info={"name": "ahp-host-acp", "version": _version()},
            on_update=ignore,
            on_permission=refuse,
            protocol_version=PROTOCOL_VERSION,
        )
        try:
            async with asyncio.timeout(30):
                await agent.connect()
                await agent.initialize()
                return await agent.quota_status()
        finally:
            await agent.aclose()

    async def refresh_options(self) -> None:
        """Ask the agent what a session can be configured with, now.

        Only with `AgentSpec.refresh_options`. A session's config schema is
        fixed when it is created, from what the agent's last `session/new`
        said (:mod:`ahp_host_acp.catalogue`), so an option that changes
        between sessions -- a list of files the agent finds on disk, say --
        is one session behind: the first session after a change is offered the
        old list and cannot pick a new value. Asking first closes that gap.

        It costs what the default avoids: the agent is started on its own, in
        the primary root with no MCP servers, and opens a session. The session
        is closed again when the agent can (`sessionCapabilities.close`);
        from an agent that cannot, it stays in the agent's history, which is
        why this is the operator's choice. A failure is logged and the last
        report stands; either way the answer is good for `REFRESH_SECONDS`.
        """
        if not self.spec.refresh_options:
            return
        async with self._refresh_lock:
            now = asyncio.get_running_loop().time()
            if self._refreshed is not None and now - self._refreshed < REFRESH_SECONDS:
                return
            try:
                await asyncio.wait_for(self._ask_agent(), REFRESH_TIMEOUT)
            except Exception as exc:  # a form must not fail because the agent answered badly
                log.warning(
                    "asking %s for its options failed: %s",
                    self.provider_id,
                    exc or type(exc).__name__,
                )
            self._refreshed = asyncio.get_running_loop().time()
        await self._agent_changed()

    async def _ask_agent(self) -> None:
        spec, cwd = self.spec, self.roots.primary
        env = dict(spec.env) if spec.env_allow is None else child_env(spec.env_allow, spec.env)

        async def connect(
            on_notification: NotificationHandler, on_request: RequestHandler
        ) -> AcpConnection:
            return await self._connect(
                launch_argv(spec, cwd),
                cwd=cwd,
                env=env,
                inherit_env=spec.env_allow is None,
                on_notification=on_notification,
                on_request=on_request,
            )

        async def ignore(update: SessionUpdate) -> None:
            return None

        async def nothing_to_permit(params: Mapping[str, Any]) -> dict[str, Any]:
            return {"outcome": "cancelled"}

        agent = AcpClient(
            connection_factory=connect,
            client_info={"name": "ahp-host-acp", "version": _version()},
            on_update=ignore,
            on_permission=nothing_to_permit,
            protocol_version=PROTOCOL_VERSION,
        )
        await agent.connect()
        try:
            await agent.initialize()
            result = await agent.new_session(cwd)
            self.catalogue.remember_capabilities(agent.agent_capabilities)
            self.catalogue.remember_new_session(result)
            session_id = result.get("sessionId")
            if isinstance(session_id, str) and agent.supports("close"):
                try:
                    await agent.close_session(session_id)
                except AcpError as exc:
                    log.warning(
                        "%s did not close the session it was asked through: %s",
                        self.provider_id,
                        exc,
                    )
        finally:
            await agent.aclose()

    def _describe(self) -> AgentInfo:
        """`AgentInfo` from the config and what the agent last reported.

        `multipleChats`: every ACP agent can hold several sessions, which is
        what a chat is here. `fork` only when the agent's last `initialize`
        said it can (`sessionCapabilities.fork`); `sideChat` only when
        `AgentSpec.side_chat` opts in, since ACP has no way to give a session
        context outside its own conversation (see :mod:`ahp_host_acp.side_chat`).
        """
        multiple: dict[str, Any] = {}
        if self.catalogue.session_capability("fork"):
            multiple["fork"] = True
        if self.spec.side_chat is not None:
            multiple["sideChat"] = True
        return AgentInfo(
            provider=self.provider_id,
            display_name=self._display_name,
            description=self._description,
            models=self.current_models(),
            capabilities={"multipleChats": multiple},
        )

    async def attach_agent_updates(self, changed: AgentInfoChanged) -> None:
        """`UpdatesAgentInfo`: keep the host's notifier for `_agent_changed`."""
        self._agent_updates = changed

    async def _agent_changed(self) -> None:
        """Republish `AgentInfo` if what the agent reported changed it.

        Called whenever it might have: a session's `session/new` (models), a
        `usage_update` (a model's context window), an `initialize` (whether
        the agent forks). The host compares and publishes `root/agentsChanged`
        only on a real difference.
        """
        described = self._describe()
        if described.to_wire() == self._info.to_wire():
            return
        self._info = described
        notify = self._agent_updates
        if notify is not None:
            try:
                await notify()
            except Exception:
                log.exception("republishing %s's agent info failed", self.provider_id)

    @property
    def default_model(self) -> str | None:
        """The config file's first model. With the agent's own list, none:
        a new session keeps the model the agent starts it with."""
        return self._configured_models[0].id if self._configured_models else None

    def current_models(self) -> tuple[ModelInfo, ...]:
        """The model picker, as things stand.

        The config file's `[[models]]` when it has any: they are a choice the
        operator made, and carry what the agent does not report (vision). The
        agent's own list otherwise -- its `model` config option, from the
        catalogue -- so an agent that can switch models gets a picker without
        a hand-written list. Either way a model's context window, when the
        config does not give one, is the size the agent last reported for it.
        """
        windows = self.catalogue.context_windows
        if self._configured_models:
            return tuple(
                dataclasses.replace(
                    model,
                    max_context_window=windows[model.id],
                    max_prompt_tokens=model.max_prompt_tokens or windows[model.id],
                )
                if model.max_context_window is None and model.id in windows
                else model
                for model in self._configured_models
            )
        return tuple(
            ModelInfo(
                id=model_id,
                name=name,
                max_context_window=windows.get(model_id),
                max_prompt_tokens=windows.get(model_id),
            )
            for model_id, name in self.catalogue.models()
        )

    def _session(self, context: AgentSessionContext, **kwargs: Any) -> AcpSession:
        session = self.session_class(
            context,
            roots=self.roots,
            spec=self.spec,
            connect=self._connect,
            default_model=self.default_model,
            catalogue=self.catalogue,
            on_agent_changed=self._agent_changed,
            **kwargs,
        )
        self._sessions.add(session)
        return session

    async def create_session(self, context: AgentSessionContext) -> AcpSession:
        await self.refresh_options()  # a no-op unless the spec asks, or just after a resolve
        session = self._session(context, config_properties=self._config_properties())
        fork = context.fork
        if fork is not None and fork.turns:
            source = next(
                (s for s in list(self._sessions) if s.context.session_uri == fork.session_uri),
                None,
            )
            await session.fork_from(source, fork)
        return session

    async def resume_session(self, context: AgentSessionContext) -> AcpSession:
        state = context.resume_state or {}
        session_id = state.get("acpSessionId")
        turns = state.get("turns")
        chats = state.get("chats")
        session = self._session(
            context,
            acp_session_id=session_id if isinstance(session_id, str) else None,
            directory=Path(cwd) if isinstance(cwd := state.get("cwd"), str) else None,
            # Absent in a state saved before turns were counted: not known.
            turns=turns if isinstance(turns, int) and not isinstance(turns, bool) else None,
            chats=chats if isinstance(chats, Mapping) else None,
        )
        if isinstance(model := state.get("model"), str):
            session.model = model
        return session

    async def resume_state_of(self, session: Any) -> Mapping[str, Any] | None:
        return session.resume_state() if isinstance(session, AcpSession) else None

    # -- ConfiguresSessions ------------------------------------------------------

    def _config_properties(self) -> dict[str, dict[str, Any]]:
        """The agent's options as session config, as it reported them last.

        The model option is left to the model picker when there is one.
        """
        return self.catalogue.options.properties(
            with_model=not self._info.models, pinned=self.spec.config_options
        )

    async def resolve_config(self, request: ConfigRequest) -> ConfigResolution:
        """The agent's options and modes, with its starting values as defaults.

        Empty until the agent has opened a session once (on this host, or on
        an earlier run with a catalogue file): options are the agent's to
        report, and asking would mean starting it, and a stray session in its
        history, just to fill in a form. `AgentSpec.refresh_options` accepts
        that cost and asks (`refresh_options`).
        """
        await self.refresh_options()
        properties = self._config_properties()
        values = {key: prop["default"] for key, prop in properties.items() if "default" in prop}
        for key, value in request.values.items():
            prop = properties.get(key)
            if prop is not None and prop.get("sessionMutable") and _accepts(prop, value):
                values[key] = value
        return ConfigResolution(properties=properties, values=values)

    async def complete_config(self, request: ConfigRequest) -> Sequence[ConfigValue]:
        """No property is `enumDynamic`: every option lists its values."""
        return ()

    # -- Completes ---------------------------------------------------------------

    async def complete(self, request: CompletionRequest) -> Sequence[CompletionItem]:
        """Slash commands: the chat's own, its session's, or what the agent offered last.

        A chat's agent session starts on its first turn, so until then the
        commands are the ones the agent reported most recently -- the same
        agent's, so the same names, short of a project's own.
        """
        if request.kind not in ("", "userMessage"):
            return ()
        commands: tuple[slash.Command, ...] | None = None
        for session in list(self._sessions):
            if session.hosts(request.chat):
                commands = session.commands_for(request.chat)
                break
        if commands is None:
            commands = self.catalogue.commands
        return slash.complete(commands, request)


def _accepts(prop: Mapping[str, Any], value: Any) -> bool:
    """Whether *value* fits a property this adapter built (a select or a boolean)."""
    if prop.get("type") == "boolean":
        return isinstance(value, bool)
    allowed = prop.get("enum")
    return isinstance(value, str) and (not isinstance(allowed, list) or value in allowed)


def _reports_options(result: Mapping[str, Any]) -> bool:
    """Whether an answer states the agent's options (each report is complete)."""
    return isinstance(result.get("configOptions"), list) or isinstance(result.get("modes"), Mapping)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text_block(content: Any) -> str:
    block = _mapping(content)
    return str(block.get("text", "")) if block.get("type") == "text" else ""


def _consume(task: asyncio.Task[Any]) -> None:
    """Retrieve a background prompt's outcome so asyncio does not log it as lost."""
    if not task.cancelled():
        task.exception()


def _version() -> str:
    from ahp_host_acp import __version__

    return __version__
