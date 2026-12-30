"""The multiplexer: one AHP endpoint for the surfaces, one AHP link per node.

A surface connects to :meth:`Gateway.serve` exactly as it would to a host. At
`initialize` the gateway authenticates the peer, asks the registry which nodes
the principal may use, and opens one AHP client link to each, handshaking as
the surface's own `clientId`. From then on it relays:

* **Requests** route to the node that owns their target (a channel the node
  has named, a file URI's authority, or the one node offering a provider);
  `listSessions` fans out to every node and merges into one flat list.
* **Actions** from the nodes are restamped onto one gateway `serverSeq`
  (`ahp_gateway.core.sequence`), and every `fromSeq` translated to match.
* **The root channel** is synthesized rather than relayed: it is merged from
  every node's (`ahp_gateway.core.root`). So is the **automation
  catalogue**, `ahp-automations://`: the union of every node's entries, each
  node's catalogue actions passed through. A new automation goes to the node
  its folder names; everything after follows the automation's owner.
* **Host-initiated requests** (a node reading a client-side resource, an
  elicitation) go back to the surface and their answer back to the node. An
  agent's extension request (`ahp-py/clientExtension`) goes only to a surface
  that holds the session and advertised its prefix (`_check_client_extension`).
* **Search** is the gateway's own channel too: a `createSearch` is split over the
  nodes and their results merged (`ahp_gateway.core.search`).
* **Telemetry** is the gateway's own channel per OTel signal, fanned in from
  every node that emits it (`ahp_gateway.core.telemetry`).

Everything else passes through verbatim except file URIs, which gain the node
as their authority (`ahp_gateway.core.uris`). No private method, header
or action type crosses either edge: gateway<->node is plain AHP (invariant 3),
and a surface cannot tell the endpoint is not a single host (invariant 1).

**Reconnect and recovery.** `reconnect` is always answered with the snapshot
arm: the gateway keeps no replay log, but it can re-dial every node and hand
back a fresh snapshot of every channel, which is exact. A node that drops (or
was down at connect time) is redialed in the background; when it answers, the
gateway closes the surface connection on purpose, and the surface's own
reconnect brings everything - that node included - back from fresh snapshots.
AHP has no server-pushed re-snapshot, so this is the one way to repair a
surface's state without inventing wire semantics.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, TypeGuard
from urllib.parse import unquote

from ahp_host import DEFAULT_OUTBOX_LIMIT, ConnectionInfo
from ahp_protocol import (
    DEFAULT_SUPPORTED_VERSIONS,
    REDUCERS,
    ROOT_URI,
    AhpError,
    InvalidProtocolVersionError,
    Transport,
    TransportClosed,
    negotiate,
)
from ahp_protocol.channels import AUTOMATIONS_URI, canonical_channel
from ahp_protocol.errors import (
    internal_error,
    invalid_params,
    provider_not_found,
    unsupported_protocol_version,
)
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    matches,
    parse_client_extension,
    prefixes_of,
)
from ahp_protocol.ext.client_meta import AUTONOMOUS_AUTOMATIONS_META_KEY
from ahp_protocol.ext.fonts import FONTS_META_KEY, fonts_of
from ahp_protocol.ext.model_responses import CREATE_MODEL_RESPONSE_METHOD
from ahp_protocol.ext.quota import (
    QUOTA_CAPABILITY,
    QUOTA_LIST_METHOD,
    QUOTA_READ_METHOD,
)
from ahp_protocol.ext.quota import source_id as quota_source_id
from ahp_protocol.ext.sharing import SESSION_GRANTS_METHOD, SESSION_SHARING_CAPABILITY

import ahp_gateway
from ahp_gateway.core.node import NodeConnector, NodeLink, open_node_link
from ahp_gateway.core.orchestrator import Orchestrator, OrchestratorConfig
from ahp_gateway.core.paging import (
    check_limit,
    decode_cursor,
    encode_cursor,
    has_more,
    merge_pages,
)
from ahp_gateway.core.root import merge_root, node_details, root_actions
from ahp_gateway.core.search import SearchEnv, Searches, advertised_targets
from ahp_gateway.core.sequence import GatewayClock, LinkSequence
from ahp_gateway.core.telemetry import SCHEME as TELEMETRY_SCHEME
from ahp_gateway.core.telemetry import Wanted, advertised, expand, node_signals
from ahp_gateway.core.telemetry import parse as parse_telemetry
from ahp_gateway.core.uris import (
    PLACE_SEPARATOR,
    VIRTUAL_ROOT,
    ChannelOwners,
    ForeignUriError,
    from_client_alias,
    is_virtual_root,
    learn_owned,
    node_of,
    qualify_file_uris,
    root_of,
    unqualify_file_uris,
)
from ahp_gateway.registry import NodeDirectory, NodeRecord, Principal

__all__ = ["Authenticator", "Gateway", "GatewayInfo"]

#: `RootState._meta` key listing the machines behind the gateway (namespaced, as
#: the spec asks of `_meta` keys; clients that do not know it ignore it).
NODES_META_KEY = "ahp-gateway/nodes"

#: A quota source's `_meta` key naming its node, by its id in `NODES_META_KEY`: nodes
#: sharing a provider id would otherwise list sources nobody can tell apart.
NODE_META_KEY = "ahp-gateway/node"


def jittered(delay: float, jitter: float, draw: Callable[[], float] = random.random) -> float:
    """`delay` spread uniformly across `delay * (1 +/- jitter)`.

    A node coming back bounces every surface connected to it, and each
    surface's reconnect re-dials every node - so without a spread, one
    recovery lines up a reconnect from every surface at once, against the
    whole fleet rather than only the node that recovered.
    """
    return delay * (1.0 + jitter * (2.0 * draw() - 1.0))


_log = logging.getLogger(__name__)

Authenticator = Callable[[ConnectionInfo], Principal | None]
"""Who the peer is, from what its handshake carried; ``None`` refuses it.

Typically reads a principal a reverse proxy asserted in a header after SSO.
Such a header is evidence only if the socket is reachable solely through
that proxy - the embedder's guarantee to make, as with `ahp_host`.
"""

#: `-32009`, the code the sibling host uses for a policy refusal (an automation the caller
#: may not manage it answers as missing, `-32008`, instead).
_REFUSED: Final = -32009

#: Params whose value is a channel some node owns, in routing precedence.
#: `automation` is an `ahp-automation:` URI, which is not a channel but is owned
#: all the same: `runAutomation`, `fetchAutomationRuns` and `validateAutomation` name one.
_CHANNEL_KEYS: Final = ("channel", "resource", "session", "sessionResource", "chat", "automation")
#: Channels every node has its own copy of, merged here rather than routed.
_MERGED: Final = frozenset({ROOT_URI, AUTOMATIONS_URI})
#: Params whose value may be a file URI naming its node.
#: `source` and `destination` are the two ends of `resourceCopy` and `resourceMove`; where
#: they are not URIs (`moveChat`'s are objects) they name no node here.
_FILE_KEYS: Final = (
    "uri",
    "root",
    "cwd",
    "workingDirectory",
    "channel",
    "resource",
    "source",
    "destination",
)
#: The subset of those that is a folder for a new session (`client_files="refuse"`).
_FOLDER_KEYS: Final = ("uri", "root", "cwd", "workingDirectory")
#: Schemes a host serves its own files under (ahp-host's `node/roots.py`), so a
#: folder in one is a path on whichever node takes it. Compared lowercased: a
#: URI scheme is case-insensitive.
_CLIENT_FILE_SCHEMES: Final = frozenset({"file", "vscode-agent-host"})
#: Asked before a session exists, often before its folder is chosen.
_SESSION_CONFIG_METHODS: Final = frozenset({"resolveSessionConfig", "sessionConfigCompletions"})
#: Read-only, so a content ref whose node is unknown can be asked of each.
_CONTENT_READS: Final = frozenset({"resourceRead", "resourceResolve"})
#: `NotFound`: what a node answers for content it does not hold.
_NOT_FOUND: Final = -32008
#: Commands that only read the channels they name; the rest drive them.
_READS: Final = frozenset(
    {
        "fetchTurns",
        "fetchDeferredTurns",
        "fetchAutomationRuns",
        "validateAutomation",
        SESSION_GRANTS_METHOD,
        "resourceList",
        "resourceRead",
        "resourceResolve",
    }
)


@dataclass(frozen=True)
class GatewayInfo:
    """What the surfaces are told they are talking to."""

    name: str = "ahp-gateway"
    version: str = ahp_gateway.__version__
    title: str | None = None

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"name": self.name, "version": self.version}
        if self.title is not None:
            wire["title"] = self.title
        return wire


class Gateway:
    def __init__(
        self,
        directory: NodeDirectory,
        connector: NodeConnector,
        authenticate: Authenticator,
        *,
        info: GatewayInfo | None = None,
        supported_versions: Sequence[str] = DEFAULT_SUPPORTED_VERSIONS,
        connect_timeout: float = 10.0,
        known_down_timeout: float = 1.0,
        redial_backoff: tuple[float, float] = (0.5, 30.0),
        redial_jitter: float = 0.25,
        orchestrator: OrchestratorConfig | None = None,
        client_files: Literal["passthrough", "refuse"] = "passthrough",
        flat_places: bool | Callable[[Principal], bool] = False,
        passthrough_node: str | Callable[[Principal], str | None] | None = None,
        max_searches: int = 8,
        outbox_limit: int = DEFAULT_OUTBOX_LIMIT,
        request_timeout: float = 120.0,
    ) -> None:
        if client_files not in ("passthrough", "refuse"):
            raise ValueError(
                f"client_files must be 'passthrough' or 'refuse', got {client_files!r}"
            )
        if not 0.0 <= redial_jitter < 1.0:
            raise ValueError(f"redial_jitter must be in [0, 1), got {redial_jitter}")
        if max_searches < 1:
            raise ValueError(f"max_searches must be at least 1, got {max_searches}")
        if outbox_limit < 1:
            raise ValueError(f"outbox_limit must be at least 1, got {outbox_limit}")
        if request_timeout <= 0:
            raise ValueError(f"request_timeout must be positive, got {request_timeout}")
        self.directory = directory
        self.connector = connector
        self.authenticate = authenticate
        self.info = info or GatewayInfo()
        self.supported_versions = tuple(supported_versions)
        self.connect_timeout = connect_timeout
        #: How long admission waits on a node whose last dial failed. Every
        #: surface's handshake waits for its slowest node, so one machine that
        #: is off would otherwise cost every connection `connect_timeout`.
        self.known_down_timeout = known_down_timeout
        #: Nodes whose last dial, from any surface, failed. Gateway-wide, since
        #: what one connection learned about a machine holds for the next.
        self.down_nodes: set[str] = set()
        #: (first delay, ceiling) in seconds, doubling, for redialing a node.
        self.redial_backoff = redial_backoff
        #: Each redial delay is spread across +/- this fraction (`jittered`).
        self.redial_jitter = redial_jitter
        #: Fleet tools for sessions of the orchestrator agent; None: not offered.
        self.orchestrator = Orchestrator(self, orchestrator) if orchestrator is not None else None
        #: What a new session's `file:` folder that names no connected node
        #: (`file:///typo/x`, bare `file:///`) becomes: "passthrough" leaves it
        #: a client-local path, so provider routing picks the node and the
        #: session opens at that node's default root; "refuse" answers
        #: InvalidParams, as for an `ahp-file` URI naming an unknown node.
        self.client_files = client_files
        #: Opt-in "flat places" layout: every (node, root) is one path segment,
        #: `ahp-file:///<node>: <root>/...`, so an editor that labels a folder by
        #: its last segment still shows which node it is on. See `core.uris`.
        self.flat_places = flat_places
        #: Opt-in per-connection passthrough: the one file-serving node whose
        #: `file:` URIs cross the gateway verbatim (a node id, or a callable
        #: from the principal to one or None). See `core.uris`.
        self.passthrough_node = passthrough_node
        #: Concurrent searches (`createSearch`) one surface connection may hold. One
        #: more is refused with PermissionDenied naming the limit, never dropped
        #: silently; each search also opens one on every node it touches, whose own
        #: per-client limit applies there.
        self.max_searches = max_searches
        #: Frames one surface connection may have queued for its socket. A surface
        #: that stops reading and overflows this is disconnected with a warning
        #: naming the connection and the limit, never silently dropped from: it
        #: reconnects and resubscribes. Other surfaces are unaffected.
        self.outbox_limit = outbox_limit
        #: Seconds a request a node makes of the surface (approval, file read, ...)
        #: waits for the surface's reply before the node gets a JSON-RPC error.
        self.request_timeout = request_timeout

    async def start(self) -> None:
        """Take up what outlives a connection: the orchestrators, if any."""
        if self.orchestrator is not None:
            await self.orchestrator.start()

    async def aclose(self) -> None:
        if self.orchestrator is not None:
            await self.orchestrator.aclose()

    async def serve(
        self,
        transport: Transport,
        *,
        peer: str | None = None,
        headers: Mapping[str, str] | None = None,
        token: str | None = None,
    ) -> None:
        """Drive one surface connection until its transport closes.

        The same signature as `ahp_host.Host.serve`, so whatever
        serves a host - that package's WebSocket server included - can serve
        the gateway.
        """
        connection = _SurfaceConnection(self, transport, peer=peer, headers=headers, token=token)
        await connection.run()


@dataclass
class _Node:
    link: NodeLink
    sequence: LinkSequence
    root: dict[str, Any]
    #: The node's own root directory (from its `defaultDirectory`), which
    #: `ahp-file:///<node>` names; None when it advertised none.
    path_root: str | None = None
    #: Under flat places, whether it serves named roots (asked once, at dial).
    #: One that does not is listed by its bare id, so its files keep the nested
    #: spelling both ways rather than gaining a `<node>: <segment>` one out.
    places: bool = False
    pump: asyncio.Task[None] | None = None
    subscribed: set[str] = field(default_factory=set)
    #: The node's `AutomationState`, when it advertised `automations`.
    automations: dict[str, Any] | None = None
    #: The OTel signals it emits: signal -> its advertised URI or template.
    telemetry: dict[str, str] = field(default_factory=dict)
    #: Its telemetry channels the gateway holds -> the surface's channels each
    #: feeds. Several, when one node channel answers two surface subscriptions
    #: (a literal logs URI serves every requested level).
    otlp: dict[str, set[str]] = field(default_factory=dict)


class _SurfaceConnection:
    def __init__(
        self,
        gateway: Gateway,
        transport: Transport,
        *,
        peer: str | None,
        headers: Mapping[str, str] | None,
        token: str | None,
    ) -> None:
        self.gateway = gateway
        self.transport = transport
        self.peer = peer
        self.headers = headers
        self.token = token
        self.initialized = False
        self.closing = False
        self.nodes: dict[str, _Node] = {}
        self._quota_routes: dict[str, tuple[str, str]] = {}
        self._quota_ids: dict[tuple[str, str], str] = {}
        #: Set by the handshake: who this connection is, and what it may use.
        self.principal: Principal | None = None
        #: Resolved once per connection, after authentication (a callable
        #: `flat_places` is asked about the principal).
        fp = gateway.flat_places
        self.flat_places = False if callable(fp) else bool(fp)
        #: Likewise resolved after authentication, and only if admitted.
        self.passthrough_node: str | None = None
        self.client_id = ""
        self.version = ""
        self.client_info: Mapping[str, Any] | None = None
        #: The surface's `locale`, which the nodes localise option labels by.
        self.locale: str | None = None
        #: The agent extension prefixes the surface advertised at `initialize` or `reconnect`
        #: (`ahp-py/clientExtensions`): passed on to every node link, and what a node's
        #: `ahp-py/clientExtension` request is held to (`_check_client_extension`).
        self.ext_prefixes: tuple[str, ...] = ()
        self.records: dict[str, NodeRecord] = {}
        self.clock = GatewayClock()
        self.owners = ChannelOwners()
        #: Content ref -> the node that named it, for `resourceRead`.
        self.content_owners = ChannelOwners()
        self.root: dict[str, Any] = merge_root([])
        #: Channels the surface holds a subscription to.
        self.subscriptions: set[str] = set()
        #: Channels mid-subscribe: one buffer per in-flight subscribe, holding
        #: the stamped frames that beat that request's snapshot home. While any
        #: buffer is open for a channel, nothing for it is sent live.
        self.pending: dict[str, list[list[tuple[int, dict[str, Any]]]]] = {}
        #: Per channel, the highest stamp already delivered to the surface, so
        #: two overlapping subscribes never release the same frame twice.
        self.delivered: dict[str, int] = {}
        #: While `initialize` is in flight, frames that must follow its reply.
        self.held: list[dict[str, Any]] | None = None
        self.outbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=gateway.outbox_limit
        )
        self.overflowed = False
        self._overflow_close: asyncio.Task[None] | None = None
        self.outbound: dict[int, asyncio.Future[Any]] = {}
        #: Which node each entry of `outbound` was made for.
        self.outbound_nodes: dict[int, str] = {}
        self.next_outbound_id = 1
        self.tasks: set[asyncio.Task[None]] = set()
        #: The searches this connection created (`ahp_gateway.core.search`).
        self.searches = Searches(
            SearchEnv(
                clock=lambda: self.clock,
                flat_places=lambda: self.flat_places,
                passthrough_node=lambda: self.passthrough_node,
                nodes=lambda: self.nodes,
                owners=lambda: self.owners,
                subscribed=lambda channel: channel in self.subscriptions,
                send=self._send,
                client_id=lambda: self.client_id,
                alias=self._alias_for_search,
                qualify=lambda value, node_id: self._qualify(
                    value, node_id, self._path_root(node_id)
                ),
                unqualify=self._unqualify,
                check_access=lambda channel: self._check_run_access(channel, write=False),
                learn=self._learn,
            ),
            limit=gateway.max_searches,
        )

    # ─── the connection loop ─────────────────────────────────────────────

    async def run(self) -> None:
        writer = asyncio.create_task(self._write_loop())
        try:
            while True:
                try:
                    message = await self.transport.receive()
                except TransportClosed:
                    return
                if message is None:
                    return
                if "method" not in message:
                    self._resolve_outbound(message)
                elif "id" in message:
                    self._spawn(self._handle_request(message))
                else:
                    try:
                        self._handle_notification(message)
                    except Exception:
                        _log.exception("surface notification failed: %s", message.get("method"))
        finally:
            # Detached first, so the pumps this cancels do not report their
            # own ends as nodes dropping out of a fleet that is shutting down.
            self.closing = True
            self.searches.close()
            nodes, self.nodes = list(self.nodes.values()), {}
            for task in list(self.tasks):
                task.cancel()
            for future in self.outbound.values():
                if not future.done():
                    future.set_exception(internal_error("surface disconnected"))
            # Together and tolerant: one node failing to close must not leave
            # the others open, the writer blocked, or the surface unclosed.
            results = await asyncio.gather(
                *(node.link.aclose() for node in nodes), return_exceptions=True
            )
            for node, result in zip(nodes, results, strict=True):
                if isinstance(result, BaseException):
                    _log.warning("closing node %s failed: %r", node.link.node_id, result)
            self._signal_writer()
            with contextlib.suppress(Exception):
                await writer
            with contextlib.suppress(Exception):
                await self.transport.close()

    async def _write_loop(self) -> None:
        while True:
            message = await self.outbox.get()
            if message is None:
                return
            try:
                await self.transport.send(message)
            except (TransportClosed, OSError):
                return

    def _spawn(self, coroutine: Any) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _send(self, message: dict[str, Any]) -> None:
        if self.held is not None:
            self.held.append(message)
        else:
            self._enqueue(message)

    def _enqueue(self, message: dict[str, Any]) -> None:
        """Queue one frame; on overflow close this connection, never drop silently.

        A dropped frame leaves the surface's state diverged with no signal. A
        closed connection is visible and recoverable: the surface reconnects.
        """
        if self.overflowed:
            return
        try:
            self.outbox.put_nowait(message)
        except asyncio.QueueFull:
            self.overflowed = True
            _log.warning(
                "surface connection %s outbox full (%d frames); closing so the surface reconnects",
                self.client_id or "?",
                self.outbox.maxsize,
            )
            self._signal_writer()
            # The writer may be stuck inside a send to a peer that stopped
            # reading, so closing the transport is what actually ends it and
            # the read loop.
            self._overflow_close = asyncio.create_task(self._close_transport())

    async def _close_transport(self) -> None:
        with contextlib.suppress(Exception):
            await self.transport.close()

    def _signal_writer(self) -> None:
        """Land the stop sentinel even on a full queue by evicting one frame."""
        try:
            self.outbox.put_nowait(None)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                self.outbox.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self.outbox.put_nowait(None)

    # ─── surface requests ────────────────────────────────────────────────

    async def _handle_request(self, message: Mapping[str, Any]) -> None:
        request_id = message["id"]
        method = str(message["method"])
        raw = message.get("params")
        params: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        # Frames that must reach the surface AFTER this reply: actions that
        # arrived for a channel while its snapshot was in flight.
        after: list[dict[str, Any]] = []
        # `initialize` subscribes to several channels and awaits between them,
        # so a channel it has finished could stream actions ahead of the reply
        # that carries its snapshot. Everything sent meanwhile is held, and
        # released behind the reply.
        holding = (
            method in {"initialize", "reconnect"} and self.held is None and not self.initialized
        )
        if holding:
            self.held = []
        reply: dict[str, Any]
        try:
            result = await self._dispatch(method, params, after)
            reply = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except AhpError as exc:
            reply = {"jsonrpc": "2.0", "id": request_id, "error": exc.to_json()}
        except Exception as exc:
            _log.exception("request %s failed", method)
            error = internal_error(f"{type(exc).__name__}: {exc}")
            reply = {"jsonrpc": "2.0", "id": request_id, "error": error.to_json()}
        released = after
        if holding:
            released = [*after, *(self.held or [])]
            self.held = None
        self._enqueue(reply)
        for frame in released:
            self._send(frame)

    async def _dispatch(
        self, method: str, params: Mapping[str, Any], after: list[dict[str, Any]]
    ) -> Any:
        if method == "ping":
            return None
        if method == "initialize":
            return await self._initialize(params, after)
        if method == "reconnect":
            return await self._reconnect(params, after)
        if not self.initialized:
            raise invalid_params("initialize must be the first request")
        if method == QUOTA_LIST_METHOD:
            return await self._list_quota_sources()
        if method == QUOTA_READ_METHOD:
            source = quota_source_id(params)
            route = self._quota_routes.get(source)
            if route is None:
                raise AhpError(_NOT_FOUND, "Quota source not found")
            route_node_id, local_source = route
            result = await self._call(route_node_id, method, {"source": local_source})
            if not isinstance(result, Mapping):
                raise internal_error("Invalid quota response from host")
            return {**result, "source": source}
        if method == "createSearch":
            # 1.2.0 (unreleased): the gateway's own channel, split over the nodes.
            # Never routed to one: a lone node's search would cover sessions and
            # chats `_check_run_access` was never asked about. Before `_from_client`:
            # the search reads the surface's own spelling of its roots itself.
            return await self.searches.create(params.get("channel"), params.get("query"))
        params = self._from_client(method, params)
        orchestrator = self.gateway.orchestrator
        if (
            orchestrator is not None
            and method != "createSession"
            and orchestrator.is_orchestrator(params.get("provider"))
        ):
            # Its settings, completions and routing are the agent it runs on.
            params = {**params, "provider": orchestrator.config.provider}
        if method == "subscribe":
            return await self._subscribe(params, after)
        for channel in _named_channels(params):
            self._check_run_access(channel, write=method not in _READS)
        if method == "listSessions":
            return await self._list_sessions(params)
        if method == "createSession":
            return await self._create_session(params)
        if method.startswith("resource") and is_virtual_root(params.get("uri")):
            return await self._virtual_root(method)
        if method == "authenticate":
            return await self._authenticate(params)
        if method in _CONTENT_READS and _is_content_ref(params.get("uri")):
            return await self._read_content(method, params)
        if method in _SESSION_CONFIG_METHODS:
            # Before routing: a lone node would otherwise take the question
            # about a folder that names no node.
            self._refuse_client_files(params)
        if method == "validateAutomation":
            # 1.2.0 (unreleased): to the node the create or update it previews
            # would go to, so its answer is that node's.
            return await self._call(self._node_for_validation(params), method, params)
        node_id = self._route(params)
        if node_id is None and method in _SESSION_CONFIG_METHODS:
            # Asked before a folder is chosen: the default node answers, and
            # the client asks again once the folder names one.
            node_id = self._default_node(params.get("provider"))
        if node_id is None and method == "listAutomationTriggerDefinitions":
            # The same question for an automation's template.
            node_id = self._default_node(params.get("provider"), automations=True)
        if node_id is None and method == "createTerminal":
            # A terminal with no folder naming a node: the default node, as for
            # the session-config questions, rather than a refusal.
            node_id = self._default_node(params.get("provider"))
        if node_id is None:
            # Nothing in the request names a node, and more than one could
            # answer it. Guessing would run the command somewhere the surface
            # did not mean.
            raise invalid_params(f"cannot tell which node {method} is for")
        if method == "createChat" and "provider" in params:
            # Before the claim below, so a refused createChat leaves no routing state.
            self._check_chat_provider(node_id)
        if method == "createChat" and isinstance(params.get("chat"), str):
            # Client-chosen, like a new session's URI: claimed before the
            # request, so it routes before any payload has named it.
            self.owners.claim(node_id, {params["chat"]})
        if method == CREATE_MODEL_RESPONSE_METHOD and isinstance(params.get("channel"), str):
            # ext-model-responses: the channel is client-chosen and private to this
            # surface's own link to the node (every surface dials its own), so the node
            # enforces "creator only"; the claim makes the pipelined `subscribe` that
            # follows route to the same node on a fleet.
            self.owners.claim(node_id, {params["channel"]})
        if method in ("createTerminal", "createResourceWatch"):
            chosen = params.get("channel")
            if isinstance(chosen, str) and canonical_channel(chosen) not in _MERGED:
                # A terminal's channel is client-chosen: claimed before the
                # request so the pipelined `subscribe` routes to the same node.
                # A watch's is receiver-assigned (learned from the result), but
                # one a client names is claimed the same way.
                self.owners.claim(node_id, {chosen})
        if method == "moveChat":
            self._check_move(node_id, params)
        return await self._call(node_id, method, params)

    async def _list_quota_sources(self) -> dict[str, Any]:
        capable = [
            node_id
            for node_id, node in self.nodes.items()
            if isinstance(_meta_of(node.link.handshake).get(QUOTA_CAPABILITY), Mapping)
        ]
        if not capable:
            raise AhpError(-32601, f"Method not found: {QUOTA_LIST_METHOD}")
        answers = await asyncio.gather(
            *(self._call(node_id, QUOTA_LIST_METHOD, {}) for node_id in capable),
            return_exceptions=True,
        )
        sources: list[dict[str, Any]] = []
        failures = 0
        for node_id, answer in zip(capable, answers, strict=True):
            if not isinstance(answer, Mapping) or not isinstance(answer.get("sources"), list):
                failures += 1
                continue
            for item in answer["sources"]:
                if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                    failures += 1
                    continue
                key = (node_id, item["id"])
                source = self._quota_ids.get(key)
                if source is None:
                    source = uuid.uuid4().hex
                    self._quota_ids[key] = source
                    self._quota_routes[source] = key
                meta = {**_meta_of(item), NODE_META_KEY: node_id}
                sources.append({**item, "id": source, "_meta": meta})
        result: dict[str, Any] = {"sources": sources}
        if failures:
            result["incomplete"] = True
        return result

    def _node_for_validation(self, params: Mapping[str, Any]) -> str:
        if "automation" in params:
            return self._node_for_automation(params.get("automation"))
        return self._node_for_new_automation(params.get("definition"))

    def _check_chat_provider(self, node_id: str) -> None:
        """Refuse a per-chat provider on a node that does not advertise it.

        The handshake offers `multipleChatProviders` when any node has it, so the
        node the session is on is checked here, before anything is forwarded.
        """
        handshake = self.nodes[node_id].link.handshake
        if not isinstance(handshake.get("multipleChatProviders"), Mapping):
            # InvalidParams, as the node itself answers: the surface sees the same
            # refusal through the gateway as from a bare host.
            raise invalid_params(f"node {node_id!r} does not advertise multipleChatProviders")

    def _check_move(self, node_id: str, params: Mapping[str, Any]) -> None:
        """Refuse moving a chat into a session on another machine.

        A chat's turns, tools and content live in its node's agent host, and
        `moveChat` is that host's own atomic operation; no host can take
        another's chat. Refused here, with a reason, rather than handed to a
        node that has never heard of the destination.
        """
        destination = params.get("destination")
        session = destination.get("session") if isinstance(destination, Mapping) else None
        owner = self.owners.owner_of(session) if isinstance(session, str) else None
        if owner is not None and owner != node_id:
            raise invalid_params(
                f"{session} is on another machine; a chat moves only between sessions on its own"
            )

    def _from_client(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        """Read a client's `file:///<node>/...` (how VS Code browses the tree) as `ahp-file`."""
        if self.passthrough_node is not None:
            return params
        nodes = set(self.records)
        aliased = from_client_alias(params, nodes, flat=self.flat_places)
        if method.startswith("resource") and isinstance(aliased, Mapping):
            uri = params.get("uri")
            aliased = {
                **aliased,
                "uri": from_client_alias(uri, nodes, root_uri=True, flat=self.flat_places),
            }
        return aliased if isinstance(aliased, Mapping) else params

    def _qualify(
        self, value: Any, node_id: str, root: str | None, *, places: bool | None = None
    ) -> Any:
        """Node -> surface, except that the passthrough node's `file:` URIs stay as they are.

        Flat only for a node that serves named roots (`places`, read off the
        node unless given): one without is listed as its bare id and browsed
        as `ahp-file:///<node>/...`, which is the spelling it must get back.
        """
        if node_id == self.passthrough_node:
            return value
        if places is None:
            node = self.nodes.get(node_id)
            places = node is not None and node.places
        return qualify_file_uris(value, node_id, root, flat=self.flat_places and places)

    def _unqualify(self, value: Any, node_id: str) -> Any:
        """Surface -> node, for what the surface sends to `node_id`.

        On a passthrough connection a plain `file:` URI is the passthrough
        node's path, so one bound for any other node raises `ForeignUriError`.
        """
        return unqualify_file_uris(
            value,
            node_id,
            self._path_root(node_id),
            flat=self.flat_places,
            files_of=self.passthrough_node,
        )

    async def _virtual_root(self, method: str) -> Any:
        """`ahp-file:///`: a read-only directory with one entry per node.

        With flat places, one per root each node serves (`<node>: <root>`); a
        node that names no roots is listed as its bare id.
        """
        if method == "resourceList":
            # Every node asked at once, listed in inventory order: one slow node
            # costs the listing its own wait, not the sum of all of them.
            listed = [
                (node_id, self.nodes[node_id]) for node_id in self.records if node_id in self.nodes
            ]
            roots: Sequence[list[str]] = (
                await asyncio.gather(*(self._node_roots(node.link) for _, node in listed))
                if self.flat_places
                else [[] for _ in listed]
            )
            entries: list[dict[str, str]] = []
            for (node_id, _), named in zip(listed, roots, strict=True):
                names = [f"{node_id}{PLACE_SEPARATOR}{root}" for root in named] or [node_id]
                entries.extend({"name": name, "type": "directory"} for name in names)
            return {"entries": entries}
        if method == "resourceResolve":
            return {"uri": VIRTUAL_ROOT, "type": "directory"}
        raise AhpError(_REFUSED, "the list of nodes is read-only")

    async def _node_roots(self, link: NodeLink) -> list[str]:
        """The named roots a node serves: the directories in its top-level listing.

        Empty when it has none to show (its top is itself the served directory,
        or it lists nothing, or does not answer in time), which is how the
        caller falls back to the bare id.
        """
        try:
            async with asyncio.timeout(self.gateway.connect_timeout):
                listed = await link.request("resourceList", {"uri": "file:///"})
        except (AhpError, OSError, TimeoutError) as exc:
            _log.info("node %s lists no roots: %r", link.node_id, exc)
            return []
        entries = listed.get("entries") if isinstance(listed, Mapping) else None
        return [
            entry["name"]
            for entry in entries or []
            if isinstance(entry, Mapping)
            and entry.get("type") == "directory"
            and isinstance(entry.get("name"), str)
            and entry["name"]
            and "/" not in entry["name"]
        ]

    def _default_node(self, provider: Any, *, automations: bool = False) -> str | None:
        """The first connected node, in inventory order, offering `provider`.

        Where a request cannot say which node it is for - a new chat with no
        folder, or its settings asked for before one is picked - it goes here.
        With `automations`, only a node that hosts them will do.
        """
        offering = set(self._nodes_offering(provider)) if isinstance(provider, str) else set()
        for node_id in self.records:
            node = self.nodes.get(node_id)
            if node is None or (automations and node.automations is None):
                continue
            if not offering or node_id in offering:
                return node_id
        return None

    async def _initialize(self, params: Mapping[str, Any], after: list[dict[str, Any]]) -> Any:
        if self.initialized:
            raise invalid_params("already initialized")
        offered = params.get("protocolVersions")
        if (
            not isinstance(offered, list)
            or not offered
            or not all(isinstance(version, str) for version in offered)
        ):
            raise invalid_params("protocolVersions must be a non-empty array of strings")
        try:
            chosen = negotiate(offered, self.gateway.supported_versions)
        except InvalidProtocolVersionError as error:
            # Spec 1.0.0 reports a malformed offer instead of skipping it.
            raise invalid_params(str(error)) from None
        if chosen is None:
            raise unsupported_protocol_version(self.gateway.supported_versions)

        client_info = params.get("clientInfo")
        locale = params.get("locale")
        await self._admit(
            params.get("clientId"),
            chosen,
            client_info if isinstance(client_info, Mapping) else None,
            locale if isinstance(locale, str) else None,
            ext_prefixes=prefixes_of(params),
        )

        snapshots: list[dict[str, Any]] = []
        wanted = [
            canonical_channel(uri) if isinstance(uri, str) else uri
            for uri in params.get("initialSubscriptions") or []
        ]
        # A URI-equivalent spelling of a merged channel is echoed back as sent.
        spelled = {
            canonical_channel(uri): uri
            for uri in params.get("initialSubscriptions") or []
            if isinstance(uri, str)
        }
        for uri in wanted:
            if not isinstance(uri, str) or uri in _MERGED:
                continue
            if uri.startswith(TELEMETRY_SCHEME):
                # Stateless: subscribed, with no snapshot to return.
                with contextlib.suppress(AhpError):
                    await self._subscribe_telemetry(uri, {})
                continue
            with contextlib.suppress(AhpError):
                snapshot = await self._subscribe_channel(uri, after)
                if snapshot is not None:
                    snapshots.append(snapshot)
        # The merged channels last and with no await after them: the snapshot,
        # the subscription and the reply are one step, so no merged action can
        # be stamped between the `fromSeq` taken here and the reply.
        if AUTOMATIONS_URI in wanted:
            catalogue = self._subscribe_automations()
            if catalogue is not None:
                snapshots.insert(0, {**catalogue, "resource": spelled[AUTOMATIONS_URI]})
        if ROOT_URI in wanted:
            snapshots.insert(0, {**self._subscribe_root(), "resource": spelled[ROOT_URI]})

        result: dict[str, Any] = {
            "protocolVersion": chosen,
            "serverSeq": self.clock.current,
            "serverInfo": self.gateway.info.to_wire(),
            "snapshots": snapshots,
        }
        result.update(self._agreed_handshake_fields())
        return result

    async def _admit(
        self,
        client_id: Any,
        version: str,
        client_info: Mapping[str, Any] | None,
        locale: str | None = None,
        *,
        ext_prefixes: tuple[str, ...] = (),
    ) -> None:
        """Authenticate, then open a link to every node the principal may use.

        Shared by both handshakes: a `reconnect` is a new connection, and it is
        authenticated and admitted from scratch - the `clientId` it asserts is
        an identifier, never a credential.
        """
        if not isinstance(client_id, str) or not client_id:
            client_id = f"gateway-{uuid.uuid4()}"
        info = ConnectionInfo(client_id, peer=self.peer, token=self.token, headers=self.headers)
        principal = self.gateway.authenticate(info)
        if principal is None:
            raise AhpError(_REFUSED, "Connection refused by policy")
        self.principal, self.client_id, self.version = principal, client_id, version
        fp = self.gateway.flat_places
        self.flat_places = bool(fp(principal)) if callable(fp) else bool(fp)
        pt = self.gateway.passthrough_node
        self.passthrough_node = pt(principal) if callable(pt) else pt
        self.client_info, self.locale = client_info, locale
        self.ext_prefixes = ext_prefixes

        # Admission before AHP (invariant 2): only nodes the registry admits
        # this principal to are ever dialed, so the rest cannot even appear.
        self.records = {r.node_id: r for r in self.gateway.directory.nodes_for(principal)}
        if self.passthrough_node is not None and self.passthrough_node not in self.records:
            _log.debug("passthrough node %r is not admitted; ignored", self.passthrough_node)
            self.passthrough_node = None
        opened = await asyncio.gather(*(self._open(r) for r in self.records.values()))
        for node in opened:
            if node is not None:
                self.nodes[node.link.node_id] = node
        self.root = self._merged_root()
        self.initialized = True
        for node in self.nodes.values():
            node.pump = self._spawn(self._pump(node))
        for node_id in self.records:
            if node_id not in self.nodes:
                self._spawn(self._redial(node_id))

    async def _reconnect(self, params: Mapping[str, Any], after: list[dict[str, Any]]) -> Any:
        """Always the snapshot arm: fresh state for every channel still there.

        There is no replay log to answer the replay arm from, and none is
        needed - every node can be re-read. A channel no node can produce is
        simply absent, which is how the snapshot arm says it is gone.
        """
        if self.initialized:
            raise invalid_params("already initialized")
        last_seen = params.get("lastSeenServerSeq")
        if isinstance(last_seen, int) and not isinstance(last_seen, bool) and last_seen > 0:
            self.clock = GatewayClock(last_seen)
        # No `protocolVersions` to negotiate: adopt the most preferred, as the
        # sibling host does.
        await self._admit(
            params.get("clientId"),
            self.gateway.supported_versions[0],
            None,
            ext_prefixes=prefixes_of(params),
        )

        wanted = [
            canonical_channel(uri)
            for uri in params.get("subscriptions") or []
            if isinstance(uri, str)
        ]
        spelled = {
            canonical_channel(uri): uri
            for uri in reversed(params.get("subscriptions") or [])
            if isinstance(uri, str)
        }
        snapshots: list[dict[str, Any]] = []
        for uri in dict.fromkeys(wanted):
            if uri in _MERGED or uri.startswith(TELEMETRY_SCHEME):
                # Telemetry is "not replayed on reconnect": stateless, so the
                # snapshot arm leaves it out, and the client re-subscribes to
                # the same fixed URIs from the live edge.
                continue
            with contextlib.suppress(AhpError):
                snapshot = await self._subscribe_channel(uri, after)
                if snapshot is not None:
                    snapshots.append(snapshot)
        if AUTOMATIONS_URI in wanted:
            catalogue = self._subscribe_automations()
            if catalogue is not None:
                snapshots.insert(0, {**catalogue, "resource": spelled[AUTOMATIONS_URI]})
        if ROOT_URI in wanted:
            snapshots.insert(0, {**self._subscribe_root(), "resource": spelled[ROOT_URI]})
        return {"type": "snapshot", "snapshots": snapshots}

    async def _redial(self, node_id: str) -> None:
        """Wait for a lost node to answer again, then bounce the surface.

        The link opened here is only proof of life and is closed at once: the
        bounce tears this connection down, and the surface's reconnect opens
        fresh links to every node and re-reads every channel from them.
        """
        record = self.records[node_id]
        delay, ceiling = self.gateway.redial_backoff
        while not self.closing:
            await asyncio.sleep(jittered(delay, self.gateway.redial_jitter))
            if self.closing:
                return
            node = await self._open(record, quiet=True)
            if node is not None:
                try:
                    await node.link.aclose()
                except Exception as exc:
                    # Still bounce: the surface's resync matters more than one
                    # probe link. But say so, since the node may now hold a
                    # connection nobody will close.
                    _log.warning("closing the probe link to %s failed: %r", node_id, exc)
                _log.info("node %s is back; closing the surface so it resyncs", node_id)
                self.closing = True
                with contextlib.suppress(Exception):
                    await self.transport.close()
                return
            delay = min(delay * 2, ceiling)

    async def _open(self, record: NodeRecord, *, quiet: bool = False) -> _Node | None:
        """Dial one node; None if it does not answer in time.

        Admission (not `quiet`) gives a node already known to be down only
        `known_down_timeout`: the surface is waiting. A redial probe (`quiet`)
        runs in the background and gives it the full `connect_timeout`, so a
        slow node still comes back - and its success clears the mark.
        """
        principal = self.principal
        assert principal is not None, "admission sets the principal before any dial"

        async def connect() -> NodeLink:
            transport = await self.gateway.connector.connect(record, principal)
            return await open_node_link(
                record.node_id,
                transport,
                client_id=self.client_id,
                protocol_version=self.version,
                client_info=self.client_info,
                locale=self.locale,
                ext_prefixes=self.ext_prefixes,
            )

        gateway = self.gateway
        known_down = record.node_id in gateway.down_nodes
        timeout = (
            gateway.known_down_timeout if known_down and not quiet else gateway.connect_timeout
        )
        try:
            link = await asyncio.wait_for(connect(), timeout)
        except Exception as exc:
            # One unreachable node degrades the fleet; it does not refuse the
            # surface. It is simply absent, as a node the principal was never
            # admitted to would be, until a redial finds it again.
            gateway.down_nodes.add(record.node_id)
            (_log.debug if quiet or known_down else _log.warning)(
                "node %s unavailable: %r", record.node_id, exc
            )
            return None
        gateway.down_nodes.discard(record.node_id)
        handshake = link.handshake
        node_seq = handshake.get("serverSeq")
        sequence = LinkSequence(self.clock, node_seq if isinstance(node_seq, int) else 0)
        root: dict[str, Any] = {}
        path_root = root_of(handshake.get("defaultDirectory"))
        # Asked before anything from the node is qualified: it decides the spelling.
        places = bool(await self._node_roots(link)) if self.flat_places else False
        automations: dict[str, Any] | None = None
        for snapshot in handshake.get("snapshots") or []:
            if not isinstance(snapshot, Mapping):
                continue
            state = self._qualify(snapshot.get("state"), record.node_id, path_root, places=places)
            if snapshot.get("resource") == ROOT_URI:
                root = state if isinstance(state, dict) else {}
            elif (
                snapshot.get("resource") == AUTOMATIONS_URI
                and isinstance(handshake.get("automations"), Mapping)
                and isinstance(state, dict)
                and isinstance(state.get("entries"), list)
            ):
                automations = state
        self._learn(record.node_id, root)
        # Each automation, and each run in its history, is this node's.
        self._learn(record.node_id, automations)
        node_id = record.node_id

        async def answer(method: str, params: Mapping[str, Any]) -> Any:
            return await self._node_request(node_id, method, params)

        link.set_request_handler(answer)
        return _Node(
            link=link,
            sequence=sequence,
            root=root,
            path_root=path_root,
            places=places,
            automations=automations,
            telemetry=node_signals(handshake),
        )

    def _agreed_handshake_fields(self) -> dict[str, Any]:
        """Handshake extras the whole fleet agrees on, and only those.

        A field one node advertises and another does not would promise the
        surface something that works on some sessions and not others -
        advertising what the fleet cannot do (invariant 4).
        """
        handshakes = [node.link.handshake for node in self.nodes.values()]
        agreed: dict[str, Any] = {}
        if not handshakes:
            return agreed
        for key in ("completionTriggerCharacters", "terminalCommandPrefix"):
            values = [handshake.get(key) for handshake in handshakes]
            if values[0] is not None and all(value == values[0] for value in values):
                agreed[key] = values[0]
        # A presence-only capability (`{}` is falsy in Python, so `is not None`):
        # advertised when ANY node has it, so one old node does not disable it for the
        # fleet. `createChat.provider` goes to the session's node, and the gateway
        # refuses it there (`_check_chat_provider`) when that node lacks it. Which
        # providers each node serves is that node's to judge -- the merged root's
        # `agents` is a union.
        if any(
            isinstance(handshake.get("multipleChatProviders"), Mapping) for handshake in handshakes
        ):
            agreed["multipleChatProviders"] = {}
        hosting = [
            handshake
            for node, handshake in zip(self.nodes.values(), handshakes, strict=True)
            if node.automations is not None and isinstance(handshake.get("automations"), Mapping)
        ]
        capabilities = [handshake["automations"] for handshake in hosting]
        if capabilities:
            # Unlike the fields above, advertised when ANY node hosts
            # automations: the catalogue holds only theirs, and a new one is
            # only ever sent to one of them, so nothing is promised that the
            # fleet cannot keep. The options are those all of them offer.
            agreed["automations"] = _common_capabilities(capabilities)
            # Every hosting node must say it runs its own automations: one that
            # needs a client to activate them would be promised otherwise.
            if all(
                _meta_of(handshake).get(AUTONOMOUS_AUTOMATIONS_META_KEY) is True
                for handshake in hosting
            ):
                agreed["_meta"] = {AUTONOMOUS_AUTOMATIONS_META_KEY: True}
        # Sharing is asked of the session's node (the methods name it by `channel`),
        # and a node without it answers `method_not_found`: so only when EVERY
        # node says `True`.
        if all(
            _meta_of(handshake).get(SESSION_SHARING_CAPABILITY) is True for handshake in handshakes
        ):
            agreed.setdefault("_meta", {})[SESSION_SHARING_CAPABILITY] = True
        # Any node's: each declaration names a file on its own node, so it is
        # good whatever the others declare.
        fonts = self._merged_fonts()
        if fonts:
            agreed.setdefault("_meta", {})[FONTS_META_KEY] = fonts
        if any(isinstance(_meta_of(h).get(QUOTA_CAPABILITY), Mapping) for h in handshakes):
            agreed.setdefault("_meta", {})[QUOTA_CAPABILITY] = {}
        # Likewise per signal: any node that emits one (`core.telemetry`).
        telemetry = advertised([node.telemetry for node in self.nodes.values()])
        if telemetry is not None:
            agreed["telemetry"] = telemetry
        # Per kind, any node that offers it (`core.search`): a search is split, and
        # a kind only goes to a node that offers it.
        search = advertised_targets(handshakes)
        if search is not None:
            agreed["search"] = {"targets": search}
        if len(self.nodes) == 1:
            # One node: its root, directly.
            ((node_id, node),) = self.nodes.items()
            directory = node.link.handshake.get("defaultDirectory")
            if isinstance(directory, str):
                agreed["defaultDirectory"] = self._qualify(directory, node_id, node.path_root)
        else:
            # Several: the list of nodes, each of which is its own root; on a
            # passthrough connection, the passthrough node's own root.
            pnode = self.nodes.get(self.passthrough_node or "")
            pdir = pnode.link.handshake.get("defaultDirectory") if pnode else None
            agreed["defaultDirectory"] = pdir if isinstance(pdir, str) else VIRTUAL_ROOT
        return agreed

    def _alias_for_search(self, value: Any) -> Any:
        """A search's roots, with a client's `file:///<node>/...` read as `ahp-file`."""
        if self.passthrough_node is not None or not isinstance(value, Mapping):
            return value
        targets = value.get("targets")
        if not isinstance(targets, list):
            return value
        # Only the URIs a target names: the query's text, globs and the rest are the
        # client's own strings, even when one looks like a `file:///<node>/` path.
        nodes = set(self.records)
        aliased = [
            {
                **target,
                **{
                    key: from_client_alias(target[key], nodes, flat=self.flat_places)
                    for key in ("roots", "chats")
                    if key in target
                },
            }
            if isinstance(target, Mapping)
            else target
            for target in targets
        ]
        return {**value, "targets": aliased}

    def _subscribe_root(self) -> dict[str, Any]:
        self.subscriptions.add(ROOT_URI)
        meta: dict[str, Any] = {NODES_META_KEY: self._nodes_meta()}
        fonts = self._merged_fonts()
        if fonts:
            # As in the handshake, and here too because a `reconnect` result has no
            # `_meta`: a node that was down at `initialize` brings its fonts back
            # with a bounce, and this snapshot is all the surface re-reads.
            meta[FONTS_META_KEY] = fonts
        state = {**self.root, "_meta": meta}
        return {"resource": ROOT_URI, "state": state, "fromSeq": self.clock.current}

    def _merged_fonts(self) -> list[dict[str, Any]]:
        """Every connected node's display fonts, each file spelled as the surface reads it.

        In inventory order, which is the precedence: a client applies the first
        declaration covering a codepoint. The same font on two nodes (one hash,
        family and set of ranges) is listed once, from the first.

        Only a `file:///` URI is taken: it is the one spelling that is rewritten to
        name this node, so any other could point the surface at another node's file
        or off the fleet. One that cannot be rewritten costs that font, not the
        handshake.
        """
        merged: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for node_id, node in self.nodes.items():
            for font in fonts_of(_meta_of(node.link.handshake)):
                if not font["uri"].startswith("file:///"):
                    continue
                try:
                    uri = self._qualify(font["uri"], node_id, node.path_root, places=node.places)
                except UnicodeError:  # a lone surrogate, which JSON can carry
                    continue
                if "sha256" in font:
                    same = (font["sha256"], font["family"], tuple(font.get("ranges") or ()))
                    if same in seen:
                        continue
                    seen.add(same)
                merged.append({**font, "uri": uri})
        return merged

    def _merged_automations(self) -> dict[str, Any] | None:
        """Every node's catalogue as one, or None when no node has one."""
        catalogues = [n.automations for n in self.nodes.values() if n.automations is not None]
        if not catalogues:
            return None
        entries: list[Any] = []
        seen: set[Any] = set()
        for catalogue in catalogues:
            for entry in catalogue.get("entries") or []:
                resource = entry.get("resource") if isinstance(entry, Mapping) else None
                # Resources are client-chosen: two nodes could hold the same
                # one. First node wins, as channel ownership does.
                if resource in seen:
                    continue
                seen.add(resource)
                entries.append(entry)
        return {"entries": entries}

    def _subscribe_automations(self) -> dict[str, Any] | None:
        state = self._merged_automations()
        if state is None:
            return None
        self.subscriptions.add(AUTOMATIONS_URI)
        return {"resource": AUTOMATIONS_URI, "state": state, "fromSeq": self.clock.current}

    def _nodes_meta(self) -> list[dict[str, Any]]:
        """The machines behind this connection, for `RootState._meta`.

        AHP has no place for "which machine": a gateway is one host to its
        surfaces (invariant 1), and a stock client needs nothing more - an
        agent offered on several machines is one agent, and the folder picks
        the machine. A client that wants to say "Claude on studio", group
        sessions by machine or offer only the agents a folder's machine runs
        reads this list; `RootState._meta` is the spec's place for metadata
        about the host itself, and clients ignore keys they do not know.

        A connected node's entry also carries what it says about itself -
        `serverInfo`, its root `_meta` and `config` - verbatim (`node_details`),
        since the merge keeps none of it. A copilotd's sealing keys are per
        process, so they are only right if a node that restarts is re-read,
        which the bounce below guarantees.

        A snapshot only: there is no root action for `_meta`. That holds
        because the list is fixed for a connection's life - admission decides
        it - and a node coming back closes the connection so it resyncs.
        """
        listed: list[dict[str, Any]] = []
        for node_id, record in self.records.items():
            node = self.nodes.get(node_id)
            entry: dict[str, Any] = {
                "id": node_id,
                "label": str(record.metadata.get("label") or node_id),
                "folder": f"{VIRTUAL_ROOT}{node_id}/",
                "connected": node is not None,
            }
            if node is not None:
                entry["agents"] = [
                    agent["provider"]
                    for agent in node.root.get("agents") or []
                    if isinstance(agent, Mapping) and isinstance(agent.get("provider"), str)
                ]
                entry.update(node_details(node.link.handshake, node.root))
            listed.append(entry)
        return listed

    async def _subscribe(self, params: Mapping[str, Any], after: list[dict[str, Any]]) -> Any:
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise invalid_params("channel is required")
        # A URI-equivalent spelling of a merged channel is that channel, and is
        # echoed back as the client sent it so the client can match its request.
        requested = channel
        channel = canonical_channel(channel)
        if channel == ROOT_URI:
            return {"snapshot": {**self._subscribe_root(), "resource": requested}}
        if self.searches.knows(channel):
            # No await between the snapshot and the subscription, so no search
            # action is stamped between them.
            found = await self.searches.subscribe(channel)
            self.subscriptions.add(channel)
            return {"snapshot": found}
        if channel == AUTOMATIONS_URI:
            catalogue = self._subscribe_automations()
            # No node hosts automations: the answer a host gives for a channel
            # it does not have.
            if catalogue is None:
                return {}
            return {"snapshot": {**catalogue, "resource": requested}}
        # `view` and `delivery` (and whatever a later version adds) are the
        # surface's to ask of the node, so they ride along untouched -- all
        # but `flowControl`. Windowed delivery (1.1.0, experimental) is a
        # credit loop per hop that this frame router does not run: a node that
        # accepted the offer would answer with no snapshot, read here as "not
        # my channel", and stall once its window filled with nobody granting
        # credit. Withheld, the node delivers ordinarily, and so does the
        # gateway -- "a server that ... declines the offer, omits
        # `flowControl` and returns an ordinary result".
        options = {
            key: value for key, value in params.items() if key not in ("channel", "flowControl")
        }
        if channel.startswith(TELEMETRY_SCHEME):
            await self._subscribe_telemetry(channel, options)
            return {}
        snapshot = await self._subscribe_channel(channel, after, options)
        return {"snapshot": snapshot} if snapshot is not None else {}

    async def _subscribe_telemetry(self, channel: str, options: Mapping[str, Any]) -> None:
        """Subscribe to one OTel signal on every node that emits it.

        A stateless channel: the answer carries no snapshot, and the surface
        is sent the nodes' batches from the moment the reply is - which is why
        the surface's subscription is recorded last, with no await after it,
        and nothing a node streams sooner is forwarded. One node refusing
        costs only its own batches; all of them refusing fails the subscribe.
        """
        try:
            wanted = parse_telemetry(channel)
        except ValueError as exc:
            raise invalid_params(str(exc)) from None
        if wanted is None:
            # An `ahp-otlp:` URI the gateway never advertised: the answer a
            # host gives for a channel it does not have. The nodes' own
            # telemetry URIs never reach a surface, so none is meant.
            return
        targets = [
            (node_id, _node_telemetry_channel(node.telemetry[wanted.signal], wanted))
            for node_id, node in self.nodes.items()
            if wanted.signal in node.telemetry
        ]
        outcomes = await asyncio.gather(
            *(
                self._call(node_id, "subscribe", {**options, "channel": uri})
                for node_id, uri in targets
            ),
            return_exceptions=True,
        )
        refusals: list[BaseException] = []
        for (node_id, uri), outcome in zip(targets, outcomes, strict=True):
            node = self.nodes.get(node_id)
            if isinstance(outcome, BaseException) or node is None:
                _log.warning("node %s refused telemetry %s: %r", node_id, uri, outcome)
                refusals.append(
                    outcome if isinstance(outcome, BaseException) else internal_error("node gone")
                )
                continue
            node.otlp.setdefault(uri, set()).add(channel)
        if targets and len(refusals) == len(targets):
            raise refusals[0]
        self.subscriptions.add(channel)

    def _unsubscribe_telemetry(self, channel: str) -> None:
        for node in self.nodes.values():
            for uri, listeners in list(node.otlp.items()):
                if channel not in listeners:
                    continue
                listeners.discard(channel)
                if not listeners:
                    del node.otlp[uri]
                    node.link.notify("unsubscribe", {"channel": uri})

    async def _subscribe_channel(
        self,
        channel: str,
        after: list[dict[str, Any]],
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        # Here, so `initialize` and `reconnect` subscribe through the same check.
        self._check_run_access(channel, write=False)
        node_id = self._route({"channel": channel})
        # The buffer opens BEFORE any node is asked - including by the probe
        # below, whose subscription to the owner IS the real one. Opened any
        # later, whatever the owner streams between its subscribe and the
        # buffer existing would match neither the buffer nor a live
        # subscription, and be dropped.
        buffer: list[tuple[int, dict[str, Any]]] = []
        self.pending.setdefault(channel, []).append(buffer)
        try:
            request = {**(options or {}), "channel": channel}
            if node_id is None:
                found = await self._probe_owner(channel, request)
                if found is None:
                    # The answer a host gives for a channel it does not know.
                    return None
                node_id, result = found
            else:
                result = await self._call(node_id, "subscribe", request)
        finally:
            buffers = self.pending[channel]
            buffers.remove(buffer)
            if not buffers:
                del self.pending[channel]
        node = self.nodes[node_id]
        node.subscribed.add(channel)
        self.subscriptions.add(channel)
        snapshot = result.get("snapshot") if isinstance(result, Mapping) else None
        if not isinstance(snapshot, Mapping):
            self._release(channel, buffer, 0, after)
            return None
        node_from = snapshot.get("fromSeq")
        from_seq = node.sequence.translate(node_from if isinstance(node_from, int) else 0)
        self._release(channel, buffer, from_seq, after)
        return {**snapshot, "fromSeq": from_seq}

    async def _probe_owner(
        self, channel: str, request: Mapping[str, Any]
    ) -> tuple[str, Any] | None:
        """Ask every node for `channel`; the first with a snapshot owns it.

        Reached when no node has named the channel yet - always the case on
        `reconnect`, where the surface's subscriptions come from a connection
        this one never saw. A node that does not know a channel answers
        `subscribe` with no snapshot, so the question is plain AHP.

        The owner's answer is kept as the subscription itself, not repeated:
        the caller's buffer has been open since before the first ask, so
        nothing the owner streams from here on can fall through. Only the
        nodes that turned out not to own it are unsubscribed.
        """
        owner: tuple[str, Any] | None = None
        for node_id in list(self.nodes):
            try:
                result = await self._call(node_id, "subscribe", request)
            except AhpError:
                continue
            found = isinstance(result, Mapping) and isinstance(result.get("snapshot"), Mapping)
            if found and owner is None:
                owner = (node_id, result)
                self.owners.claim(node_id, {channel})
                continue
            if found and owner is not None:
                # Two nodes claim one channel: two clients minted the same URI,
                # or a node answers for one it does not own. First writer wins,
                # as everywhere else, but it should not happen silently.
                _log.warning(
                    "channel %s is on %s and %s; keeping %s", channel, owner[0], node_id, owner[0]
                )
            node = self.nodes.get(node_id)
            if node is not None:
                node.link.notify("unsubscribe", {"channel": channel})
        return owner

    def _release(
        self,
        channel: str,
        buffer: list[tuple[int, dict[str, Any]]],
        from_seq: int,
        after: list[dict[str, Any]],
    ) -> None:
        # What the snapshot already contains must not be applied twice, and
        # nor must what an overlapping subscribe of the same channel released.
        floor = max(from_seq, self.delivered.get(channel, 0))
        for stamp, frame in buffer:
            if stamp > floor:
                after.append(frame)
                floor = stamp
        self.delivered[channel] = floor

    async def _list_sessions(self, params: Mapping[str, Any]) -> Any:
        limit = check_limit(params.get("limit"))
        cursor = params.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise invalid_params("cursor must be a string")
        positions = decode_cursor(cursor) if cursor is not None else {}

        # Anything else the surface asked (a later version's filter) goes to
        # every node as it came; only the page window is the gateway's.
        extra = {key: value for key, value in params.items() if key not in ("cursor", "limit")}

        async def fetch(node_id: str, node_cursor: str | None, count: int) -> Mapping[str, Any]:
            request: dict[str, Any] = {**extra, "channel": ROOT_URI, "limit": count}
            if node_cursor is not None:
                request["cursor"] = node_cursor
            result = await self._call(node_id, "listSessions", request)
            return result if isinstance(result, Mapping) else {}

        items, resumed = await merge_pages(list(self.nodes), positions, limit, fetch)
        result: dict[str, Any] = {"items": items}
        if has_more(resumed):
            result["nextCursor"] = encode_cursor(resumed)
        return result

    async def _create_session(self, params: Mapping[str, Any]) -> Any:
        channel = params.get("channel")
        if not isinstance(channel, str):
            raise invalid_params("channel is required")
        self._refuse_client_files(params)
        orchestrator = self.gateway.orchestrator
        if orchestrator is not None and orchestrator.is_orchestrator(params.get("provider")):
            return await self._create_orchestrator(orchestrator, channel, params)
        if orchestrator is not None and orchestrator.is_flow(params.get("provider")):
            return await self._create_flow(orchestrator, channel, params)
        node_id = self._node_for_new_session(params)
        # Claimed before the request, so an action the node publishes for the
        # new session ahead of its reply already has somewhere to go.
        self.owners.claim(node_id, {channel})
        return await self._call(node_id, "createSession", params)

    async def _create_orchestrator(
        self, orchestrator: Orchestrator, channel: str, params: Mapping[str, Any]
    ) -> None:
        """Created by the orchestrator's own connection, on the surface's URI.

        The node is chosen as for the agent it runs on, except that a
        configured node wins over the default when no folder names one.
        """
        base = {**params, "provider": orchestrator.config.provider}
        preferred = orchestrator.config.node
        if self._node_named_by_files(base) is None and preferred in self.nodes:
            node_id = str(preferred)
        else:
            node_id = self._node_for_new_session(base)
        self.owners.claim(node_id, {channel})
        try:
            outgoing = self._unqualify(base, node_id)
        except ForeignUriError as exc:
            raise invalid_params(str(exc)) from exc
        assert self.principal is not None, "admission sets the principal"
        await orchestrator.create(self.principal, node_id, outgoing)
        # `createSession` answers null.
        return

    async def _create_flow(
        self, orchestrator: Orchestrator, channel: str, params: Mapping[str, Any]
    ) -> None:
        """A flow session: created like an orchestrator's, on the agent asked for."""
        node_id = self._node_for_new_session(params)
        self.owners.claim(node_id, {channel})
        try:
            outgoing = self._unqualify(params, node_id)
        except ForeignUriError as exc:
            raise invalid_params(str(exc)) from exc
        assert self.principal is not None, "admission sets the principal"
        await orchestrator.create_flow(self.principal, node_id, outgoing)
        # `createSession` answers null.
        return

    def _node_for_new_session(self, params: Mapping[str, Any]) -> str:
        named = self._node_named_by_files(params)
        if named is not None:
            return named
        provider = params.get("provider")
        if isinstance(provider, str):
            offering = self._nodes_offering(provider)
            if len(offering) == 1:
                return offering[0]
            if not offering:
                raise provider_not_found(provider)
            # Several nodes run it and nothing names one: a folder-less chat.
            default = self._default_node(provider)
            assert default is not None  # `offering` is non-empty and connected
            return default
        if len(self.nodes) == 1:
            return next(iter(self.nodes))
        raise invalid_params("createSession needs a provider or a working directory")

    async def _authenticate(self, params: Mapping[str, Any]) -> Any:
        """Hand a token to every node that could want it.

        `authenticate` rides the root channel and names only a resource, so
        nothing in it picks a node. It goes to each node whose agents
        advertise that resource; when none does (a challenge raised live, by
        an MCP server or a tool call), to every connected node, since the one
        that raised it will take the token and the rest refuse it. It succeeds
        if any node accepts, and fails with the first refusal if none does.

        A token carrying a `target` is the exception: it is for one consumer in
        one session, so it goes to the node that owns that session and nowhere
        else. Offering it to the rest would hand a credential scoped to one MCP
        server to machines that have no such server, defeating the scoping.
        """
        resource = params.get("resource")
        if "target" in params:
            return await self._call(self._target_node(params["target"]), "authenticate", params)
        targets = [
            node_id
            for node_id, node in self.nodes.items()
            if any(
                isinstance(agent, Mapping)
                and any(
                    isinstance(meta, Mapping) and meta.get("resource") == resource
                    for meta in agent.get("protectedResources") or []
                )
                for agent in node.root.get("agents") or []
            )
        ] or list(self.nodes)
        if not targets:
            raise AhpError(_NOT_FOUND, "no node is connected")
        outcomes = await asyncio.gather(
            *(self._call(node_id, "authenticate", params) for node_id in targets),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if not isinstance(outcome, BaseException):
                return outcome
        first = outcomes[0]
        assert isinstance(first, BaseException)
        raise first

    def _target_node(self, target: Any) -> str:
        """The node a targeted `authenticate` is for: the one owning its session.

        The session is a write target, so another principal's flow run is
        refused here exactly as for any request naming it. A target that names
        no session (a `kind` the gateway does not know, say) cannot be routed
        and is refused rather than broadcast; what a `kind` means beyond that
        is the node's to decide.
        """
        session = target.get("session") if isinstance(target, Mapping) else None
        if not isinstance(session, str) or not session:
            raise invalid_params("authenticate target must name a session")
        self._check_run_access(session, write=True)
        owner = self.owners.owner_of(session)
        if owner is None:
            raise invalid_params(f"no node has the session {session} named by the target")
        if owner not in self.nodes:
            raise invalid_params(f"node {owner!r} for the session {session} is not connected")
        return owner

    def _nodes_offering(self, provider: str) -> list[str]:
        return [
            node_id
            for node_id, node in self.nodes.items()
            if any(
                isinstance(agent, Mapping) and agent.get("provider") == provider
                for agent in node.root.get("agents") or []
            )
        ]

    def _refuse_client_files(self, params: Mapping[str, Any]) -> None:
        """With `client_files="refuse"`, refuse a folder left as a `file:` URI.

        By now every `file:///<node>/...` naming a node in the inventory has
        been read as `ahp-file`, so a `file:` folder still here names no node
        of this connection - a mistyped id, or bare `file:///`. Passed through
        it would route by provider to a node that opens it at its own root.
        """
        if self.gateway.client_files != "refuse" or self.passthrough_node is not None:
            return
        for value in _file_candidates(params, _FOLDER_KEYS):
            if _is_client_file(value):
                rest = value.partition(":")[2]
                name = unquote(rest.lstrip("/").partition("/")[0])
                raise invalid_params(f"no node {name!r} is available to this connection")

    def _node_named_by_files(self, params: Mapping[str, Any]) -> str | None:
        """The node every file URI in the request names, if any names one.

        `workingDirectories` is where a session's directory travels
        (`CreateSessionParams`, and the `resolveSessionConfig` a client sends
        ahead of it); the single-URI keys cover the resource family.
        """
        authorities = {
            authority
            for authority in (
                node_of(value, flat=self.flat_places)
                for value in _file_candidates(params, _FILE_KEYS)
            )
            if authority
        }
        if not authorities:
            return self._passthrough_named(params)
        if len(authorities) > 1:
            raise invalid_params(
                f"request names files on more than one node: {', '.join(sorted(authorities))}"
            )
        (authority,) = authorities
        if authority not in self.nodes:
            raise invalid_params(f"no node {authority!r} is available to this connection")
        return authority

    def _passthrough_named(self, params: Mapping[str, Any]) -> str | None:
        """The passthrough node, when the request carries a plain `file:` folder."""
        node_id = self.passthrough_node
        if node_id is None or node_id not in self.nodes:
            return None
        if any(_is_client_file(v) for v in _file_candidates(params, _FOLDER_KEYS)):
            return node_id
        return None

    def _route(self, params: Mapping[str, Any]) -> str | None:
        for key in _CHANNEL_KEYS:
            value = params.get(key)
            if isinstance(value, str) and canonical_channel(value) not in _MERGED:
                owner = self.owners.owner_of(value)
                if owner is None:
                    continue
                if owner not in self.nodes:
                    # Known, and gone. Falling through would hand the request
                    # to whichever node the later rules pick - the wrong one.
                    raise AhpError(_NOT_FOUND, f"node {owner!r} for {value} is not connected")
                return owner
        named = self._node_named_by_files(params)
        if named is not None:
            return named
        provider = params.get("provider")
        if isinstance(provider, str):
            offering = self._nodes_offering(provider)
            if len(offering) == 1:
                return offering[0]
        if len(self.nodes) == 1:
            return next(iter(self.nodes))
        return None

    async def _call(self, node_id: str, method: str, params: Mapping[str, Any]) -> Any:
        node = self.nodes.get(node_id)
        if node is None:
            raise AhpError(_NOT_FOUND, f"node {node_id!r} is not connected")
        try:
            outgoing = self._unqualify(params, node_id)
        except ForeignUriError as exc:
            raise invalid_params(str(exc)) from exc
        result = self._qualify(
            await node.link.request(method, outgoing),
            node_id,
            node.path_root,
        )
        self._learn(node_id, result)
        return result

    def _learn(self, node_id: str, payload: Any) -> None:
        """Remember the channels and content refs a node's payload names."""
        channels, content = learn_owned(payload)
        self.owners.claim(node_id, channels)
        self.content_owners.claim(node_id, content)

    async def _read_content(self, method: str, params: Mapping[str, Any]) -> Any:
        """Read a content ref from the node that minted it.

        A `ContentRef`'s URI is host-minted and opaque, so nothing in it says
        which machine it is on. The node that named it in a payload answers,
        and only that node: like a channel's, its read is never rerouted, since
        another host may mint the same string for different bytes. One no
        payload named - asked on a fresh connection, or after a `reconnect` -
        is asked of each node in inventory order. That is safe because these
        commands only read: a node without it answers `NotFound`, and the
        first that has it answers and is remembered as its owner.
        """
        uri = params["uri"]
        owner = self.content_owners.owner_of(uri) or self.owners.owner_of(uri)
        if owner is not None:
            return await self._call(owner, method, params)
        failures: list[AhpError] = []
        for node_id in [node_id for node_id in self.records if node_id in self.nodes]:
            try:
                result = await self._call(node_id, method, params)
            except AhpError as exc:
                failures.append(exc)
                continue
            self.content_owners.claim(node_id, {uri})
            return result
        if not failures:
            raise AhpError(_NOT_FOUND, "no node is connected")
        # The most telling refusal: a node that has it but will not share it
        # says more than the ones that never had it.
        raise next((exc for exc in failures if exc.code != _NOT_FOUND), failures[0])

    # ─── surface notifications ───────────────────────────────────────────

    def _handle_notification(self, message: Mapping[str, Any]) -> None:
        if not self.initialized:
            return
        method = message.get("method")
        raw = message.get("params")
        params: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        if method == "unsubscribe":
            channel = params.get("channel")
            if not isinstance(channel, str):
                return
            channel = canonical_channel(channel)
            self.subscriptions.discard(channel)
            if self.searches.knows(channel):
                self.searches.unsubscribed(channel)
                return
            if channel.startswith(TELEMETRY_SCHEME):
                self._unsubscribe_telemetry(channel)
                return
            for node in self.nodes.values():
                if channel in node.subscribed:
                    node.subscribed.discard(channel)
                    node.link.notify("unsubscribe", {"channel": channel})
        elif method == "dispatchAction":
            own = params.get("channel")
            if isinstance(own, str) and self.searches.knows(own):
                # A search's query, read as the surface spelled it.
                reason = self.searches.dispatch(params)
                if reason is not None:
                    self._reject(params, reason)
                return
            # A message's attachments and a chat's working directory arrive here.
            if self.passthrough_node is None:
                aliased = from_client_alias(params, set(self.records), flat=self.flat_places)
                params = aliased if isinstance(aliased, Mapping) else params
            channel = params.get("channel")
            if isinstance(channel, str) and canonical_channel(channel) != channel:
                channel = canonical_channel(channel)
                params = {**params, "channel": channel}
            if channel == ROOT_URI:
                # The merged root has no config to change (see core.root), and
                # no single node owns the others. A model source action is
                # refused out loud: the spec requires a registration to be
                # rejected where `modelSourceRegistration` is not advertised.
                action = params.get("action")
                kind = action.get("type") if isinstance(action, Mapping) else None
                if isinstance(kind, str) and kind.startswith("root/modelSource"):
                    self._reject(params, "this gateway does not support model source registration")
                return
            try:
                self._check_run_access(channel, write=True)
            except AhpError as exc:
                self._reject(params, exc.message)
                return
            if channel == AUTOMATIONS_URI:
                node_id = self._node_for_automation_action(params)
                if node_id is None:
                    return
            else:
                try:
                    node_id = self._route(params)
                except AhpError as exc:
                    # The channel's node is known and gone: dropped silently,
                    # the surface's optimistic prediction would stay applied.
                    self._reject(params, exc.message)
                    return
            if node_id is None:
                # The spec ignores an action on a channel that does not exist.
                _log.debug("dispatchAction for an unroutable channel: %r", channel)
                return
            target = self.nodes.get(node_id)
            if target is None:
                self._reject(params, f"node {node_id!r} is not connected")
                return
            try:
                outgoing = self._unqualify(params, node_id)
            except ForeignUriError as exc:
                # A session's agent loop runs on one machine and cannot reach
                # another's disk, so this is refused - but out loud: dropped
                # silently, the surface's optimistic prediction stays applied.
                _log.debug("dispatchAction naming another node's file rejected: %s", exc)
                self._reject(params, str(exc))
                return
            target.link.notify("dispatchAction", outgoing)
        # Unknown notifications are ignored, per the additive-change guarantee.

    def _node_for_automation_action(self, dispatch: Mapping[str, Any]) -> str | None:
        """Where a catalogue action goes, or None having refused it out loud."""
        action = dispatch.get("action")
        action = action if isinstance(action, Mapping) else {}
        try:
            if action.get("type") == "automation/createRequested":
                return self._node_for_new_automation(action.get("definition"))
            return self._node_for_automation(action.get("resource"))
        except AhpError as exc:
            self._reject(dispatch, exc.message)
            return None

    def _node_for_new_automation(self, definition: Any) -> str:
        """The node a new automation goes to.

        The one its template's folder names, else the one offering its
        provider, else the first that hosts automations - exactly how a new
        session picks its machine, since each run is one.
        """
        session = definition.get("session") if isinstance(definition, Mapping) else None
        template = session if isinstance(session, Mapping) else {}
        self._refuse_client_files(template)
        node_id = self._node_named_by_files(template)
        if node_id is None:
            node_id = self._default_node(template.get("provider"), automations=True)
        node = self.nodes.get(node_id) if node_id is not None else None
        if node_id is None or node is None or node.automations is None:
            raise AhpError(_REFUSED, "no machine that runs automations can take this one")
        return node_id

    def _node_for_automation(self, resource: Any) -> str:
        """The node that owns an existing automation (`NotFound` if none does)."""
        owner = self.owners.owner_of(resource) if isinstance(resource, str) else None
        if owner is None:
            hosting = [n for n, node in self.nodes.items() if node.automations is not None]
            if len(hosting) == 1:
                owner = hosting[0]
        if owner is None or owner not in self.nodes:
            raise AhpError(_NOT_FOUND, f"no connected machine has {resource}")
        return owner

    # ─── node -> surface ─────────────────────────────────────────────────

    async def _pump(self, node: _Node) -> None:
        node_id = node.link.node_id
        try:
            async for frame in node.link.frames():
                try:
                    self._relay(node, frame)
                except Exception:
                    _log.exception("relaying a frame from %s failed", node_id)
        finally:
            if self.nodes.get(node_id) is node:
                self._drop_node(node_id)

    def _relay(self, node: _Node, frame: dict[str, Any]) -> None:
        node_id = node.link.node_id
        params = frame.get("params")
        params = params if isinstance(params, Mapping) else {}
        if frame.get("method") == "action":
            node_seq = params.get("serverSeq")
            # Stamped first and unconditionally, filtered or not: the
            # translation of a later `fromSeq` depends on every action this
            # link has carried, not only the ones the surface saw.
            stamp = node.sequence.stamp(node_seq if isinstance(node_seq, int) else None)
            sub_channel = params.get("channel")
            if isinstance(sub_channel, str) and self.searches.handles(sub_channel):
                # A node's share of a search: merged and re-dispatched under the
                # surface's own channel, never forwarded.
                self.searches.on_action(sub_channel, params)
                return
            envelope = self._qualify(params, node_id, node.path_root)
            channel = envelope.get("channel")
            if channel == ROOT_URI:
                self._apply_root(node, envelope.get("action"))
                return
            self._learn(node_id, envelope)
            if channel == AUTOMATIONS_URI:
                self._apply_automations(node, envelope)
            forwarded = {
                "jsonrpc": "2.0",
                "method": "action",
                "params": {**envelope, "serverSeq": stamp},
            }
            if isinstance(channel, str) and channel in self.pending:
                for buffer in self.pending[channel]:
                    buffer.append((stamp, forwarded))
            elif isinstance(channel, str) and channel in self.subscriptions:
                self.delivered[channel] = stamp
                self._send(forwarded)
            return
        method = frame.get("method")
        if isinstance(method, str) and method.startswith("otlp/"):
            self._relay_telemetry(node, method, params)
            return
        qualified = self._qualify(params, node_id, node.path_root)
        self._learn(node_id, qualified)
        if qualified.get("channel") == ROOT_URI and ROOT_URI not in self.subscriptions:
            return
        self._send({"jsonrpc": "2.0", "method": method, "params": qualified})

    def _relay_telemetry(self, node: _Node, method: str, params: Mapping[str, Any]) -> None:
        """One node's OTLP batch, onto each surface channel it feeds.

        Only a channel the gateway subscribed to on the surface's behalf, and
        only while the surface still holds it: a batch for anything else was
        never agreed to. The payload is OTLP/JSON and goes verbatim - not even
        file URIs in it are rewritten.
        """
        channel = params.get("channel")
        listeners = node.otlp.get(channel) if isinstance(channel, str) else None
        for surface_channel in sorted(listeners or ()):
            if surface_channel in self.subscriptions:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": method,
                        "params": {**params, "channel": surface_channel},
                    }
                )

    def _apply_root(self, node: _Node, action: Any) -> None:
        if not isinstance(action, Mapping):
            return
        reduced = REDUCERS["root"](node.root, action)
        node.root = reduced if isinstance(reduced, dict) else node.root
        self._learn(node.link.node_id, node.root)
        self._republish_root()

    def _apply_automations(self, node: _Node, envelope: Mapping[str, Any]) -> None:
        """Keep the node's catalogue current. The action itself is relayed as
        it came: one node's `automation/set` or `automation/removed` is the
        same change to the union, and an echo must reach its dispatcher."""
        action = envelope.get("action")
        if node.automations is None or not isinstance(action, Mapping):
            return
        if "rejectionReason" in envelope:
            return
        reduced = REDUCERS["automation"](node.automations, action)
        if isinstance(reduced, dict):
            node.automations = reduced

    def _check_run_access(self, channel: Any, *, write: bool) -> None:
        """Refuse *channel* when it belongs to another principal's orchestrator or flow session.

        The one choke point for run isolation: every subscribe (`initialize`'s
        and `reconnect`'s included), every request naming a channel and every
        client action passes through here. A flow session runs as the principal
        who started it, its calls are started as that principal, and the engine
        reads their results back as its `agent()` returns. Another principal
        reading any of them would see that user's work, and driving one
        (prompting, queueing, resuming, cancelling, answering its approvals,
        disposing it) would steer what their run gets back (plan §9 of
        ahp-host-flow: one principal's run never drives another's sessions, nor
        another principal a run's). So the flow session, every session its run
        started and every chat of either are listed like any session but are
        the run's principal's alone: *write* says which the caller wants, and
        both are refused alike. An orchestrator session (and every session it
        started) is owned the same way: it acts with its principal's fleet
        access, so it is that principal's alone.
        """
        orchestrator = self.gateway.orchestrator
        if orchestrator is None or not isinstance(channel, str):
            return
        owner = orchestrator.run_owner(channel)
        principal = self.principal
        if owner is None or (principal is not None and owner.subject == principal.subject):
            return
        verb = "driven" if write else "read"
        raise AhpError(
            _REFUSED, f"this session belongs to another user's flow run and cannot be {verb} here"
        )

    def _reject(self, dispatch: Mapping[str, Any], reason: str) -> None:
        """Echo a surface's own dispatch back to it, refused.

        AHP has a rejected client action echoed with `rejectionReason` so the
        client reverts its optimistic prediction. The node never saw this one,
        so the gateway stamps the echo from its own clock, and holds it behind
        an in-flight subscribe exactly as `_relay` holds a node's actions.
        """
        channel = dispatch.get("channel")
        action = dispatch.get("action")
        client_seq = dispatch.get("clientSeq")
        if not (
            isinstance(channel, str) and isinstance(action, Mapping) and isinstance(client_seq, int)
        ):
            return
        stamp = self.clock.tick()
        echo = {
            "jsonrpc": "2.0",
            "method": "action",
            "params": {
                "channel": channel,
                "action": dict(action),
                "serverSeq": stamp,
                "origin": {"clientId": self.client_id, "clientSeq": client_seq},
                "rejectionReason": reason,
            },
        }
        if channel in self.pending:
            for buffer in self.pending[channel]:
                buffer.append((stamp, echo))
        elif channel in self.subscriptions:
            self.delivered[channel] = stamp
            self._send(echo)

    def _merged_root(self) -> dict[str, Any]:
        """Every node's root as one, plus the orchestrator when it can run."""
        merged = merge_root([node.root for node in self.nodes.values()])
        orchestrator = self.gateway.orchestrator
        if orchestrator is not None:
            entry = orchestrator.agent_entry(merged["agents"])
            if entry is not None:
                merged["agents"].append(entry)
        return merged

    def _republish_root(self) -> None:
        before, self.root = self.root, self._merged_root()
        if ROOT_URI not in self.subscriptions:
            return
        for action in root_actions(before, self.root):
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "action",
                    "params": {
                        "channel": ROOT_URI,
                        "action": action,
                        "serverSeq": self.clock.tick(),
                    },
                }
            )

    def _drop_node(self, node_id: str) -> None:
        _log.warning("node %s link closed", node_id)
        node = self.nodes.pop(node_id, None)
        self.searches.node_dropped(node_id)
        # Requests made for this node can no longer be answered to anyone.
        for request_id, owner in list(self.outbound_nodes.items()):
            future = self.outbound.get(request_id)
            if owner == node_id and future is not None and not future.done():
                future.set_exception(internal_error(f"node {node_id} disconnected"))
        if node is not None and node.automations is not None:
            self._retract_automations(node.automations)
        # Ownership is kept on purpose: a request for one of this node's
        # channels must be refused as "not connected", not rerouted to
        # whichever node the fallback rules would pick.
        self._republish_root()
        if not self.closing and node_id in self.records:
            self._spawn(self._redial(node_id))

    def _retract_automations(self, catalogue: Mapping[str, Any]) -> None:
        """Take a departed node's automations out of the surface's catalogue.

        The node's copy is what went, so `automation/removed` says exactly
        that; they come back with the node, when the surface resyncs.
        """
        if AUTOMATIONS_URI not in self.subscriptions:
            return
        remaining = {
            entry.get("resource")
            for entry in (self._merged_automations() or {}).get("entries") or []
            if isinstance(entry, Mapping)
        }
        for entry in catalogue.get("entries") or []:
            resource = entry.get("resource") if isinstance(entry, Mapping) else None
            if not isinstance(resource, str) or resource in remaining:
                continue
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "action",
                    "params": {
                        "channel": AUTOMATIONS_URI,
                        "action": {"type": "automation/removed", "resource": resource},
                        "serverSeq": self.clock.tick(),
                    },
                }
            )

    # ─── node -> surface requests ────────────────────────────────────────

    def _path_root(self, node_id: str) -> str | None:
        node = self.nodes.get(node_id)
        return node.path_root if node is not None else None

    def _check_client_extension(self, node_id: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Refuse a node's `ahp-py/clientExtension` unless this surface may answer it.

        The node picks the client itself, but a node is not trusted to: what an agent sent
        reaches the surface, and the surface's answer steers that agent. So the surface is
        asked only when the session is one of this node's, this surface holds a subscription
        to it through this node, the method is under a prefix this surface advertised, and the
        session is not another principal's run (`_check_run_access`, which checks run ownership
        only: whether the caller may drive or only view it is enforced on the node). A refusal is
        `-32009`, which the node hands the agent as the client's error; params that are malformed
        are `invalid_params`, and no answer in time is `internal_error` (`_node_request`).

        Returns the validated params, the ones to forward: a `channel` that is present and
        differs from `session` is refused, so the surface never sees a channel other than the
        one checked.
        """
        parsed = parse_client_extension(params)
        session = canonical_channel(parsed["session"])
        channel = params.get("channel")
        if channel is not None and (
            not isinstance(channel, str) or canonical_channel(channel) != session
        ):
            raise invalid_params("channel must be the session")
        node = self.nodes.get(node_id)
        if (
            node is None
            or self.owners.owner_of(session) != node_id
            or session not in node.subscribed
            or session not in self.subscriptions
        ):
            raise AhpError(_REFUSED, "this connection does not hold that session")
        if not matches(self.ext_prefixes, parsed["method"]):
            raise AhpError(_REFUSED, "this connection did not advertise that extension prefix")
        self._check_run_access(session, write=True)
        return dict(parsed)

    async def _node_request(self, node_id: str, method: str, params: Mapping[str, Any]) -> Any:
        relayed = method == CLIENT_EXTENSION_METHOD
        if relayed:
            params = self._check_client_extension(node_id, params)
        request_id = self.next_outbound_id
        self.next_outbound_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.outbound[request_id] = future
        self.outbound_nodes[request_id] = node_id
        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                # The agent's own params are the agent's: no file URI in them is rewritten.
                "params": dict(params)
                if relayed
                else self._qualify(params, node_id, self._path_root(node_id)),
            }
        )
        try:
            async with asyncio.timeout(self.gateway.request_timeout):
                result = await future
        except TimeoutError:
            raise internal_error("surface did not answer in time") from None
        finally:
            self.outbound.pop(request_id, None)
            self.outbound_nodes.pop(request_id, None)
        if relayed:
            return result
        try:
            return unqualify_file_uris(
                result, node_id, self._path_root(node_id), flat=self.flat_places
            )
        except ForeignUriError as exc:
            raise invalid_params(str(exc)) from exc

    def _resolve_outbound(self, message: Mapping[str, Any]) -> None:
        request_id = message.get("id")
        future = self.outbound.get(request_id) if isinstance(request_id, int) else None
        if future is None or future.done():
            _log.debug("dropping unmatched response frame")
            return
        error = message.get("error")
        if isinstance(error, Mapping):
            code = error.get("code")
            future.set_exception(
                AhpError(
                    code if isinstance(code, int) else -32603,
                    str(error.get("message", "")),
                    error.get("data"),
                )
            )
        else:
            future.set_result(message.get("result"))


def _is_client_file(value: Any) -> TypeGuard[str]:
    """Whether *value* is a plain local-file URI, in any spelling a host accepts."""
    if not isinstance(value, str):
        return False
    scheme, colon, _ = value.partition(":")
    return bool(colon) and scheme.lower() in _CLIENT_FILE_SCHEMES


def _file_candidates(params: Mapping[str, Any], keys: Sequence[str]) -> list[Any]:
    """The values that may be a file URI picking a request's node: each of *keys*,
    then every `workingDirectories` entry (where a session's folders travel)."""
    candidates: list[Any] = [params.get(key) for key in keys]
    directories = params.get("workingDirectories")
    if isinstance(directories, list):
        candidates.extend(directories)
    return candidates


def _named_channels(params: Mapping[str, Any]) -> list[str]:
    """Every channel a request names: its routing keys, and the session or chat it
    reads from or moves into (`fork.session`, `source.chat`, `destination.session`)."""
    named = [params.get(key) for key in _CHANNEL_KEYS]
    for key, inner in (("fork", "session"), ("source", "chat"), ("destination", "session")):
        nested = params.get(key)
        if isinstance(nested, Mapping):
            named.append(nested.get(inner))
    return [value for value in named if isinstance(value, str)]


def _is_content_ref(uri: Any) -> bool:
    """A URI only the node that minted it can resolve: not a file on a node
    (`ahp-file`), and not the client's own (`file`)."""
    return isinstance(uri, str) and not uri.startswith(("file:", "ahp-file:"))


def _node_telemetry_channel(advertised_uri: str, wanted: Wanted) -> str:
    """The node's own channel for what the surface asked, its template expanded."""
    return expand(advertised_uri, {"level": wanted.level} if wanted.level is not None else {})


def _meta_of(handshake: Mapping[str, Any]) -> Mapping[str, Any]:
    meta = handshake.get("_meta")
    return meta if isinstance(meta, Mapping) else {}


def _common_capabilities(capabilities: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """`AutomationCapabilities` every hosting node offers.

    A presence capability (`create`, `schedules`, `oneTime`, `runCancellation`,
    `customizations`, `validate`) only if all have it; `targets` only if all have
    it, holding the run targets all of them offer; the history limit is the
    smallest; a schedule interval floor the largest - the promise every node can
    keep.
    """
    merged: dict[str, Any] = {}
    for key in ("create", "oneTime", "runCancellation", "customizations", "validate"):
        if all(isinstance(each.get(key), Mapping) for each in capabilities):
            merged[key] = {}
    if all(isinstance(each.get("targets"), Mapping) for each in capabilities):
        # `newSession` is always supported, so `{}` still says "targets may be set".
        merged["targets"] = {
            target: {}
            for target in ("previousSession", "chat")
            if all(isinstance(each["targets"].get(target), Mapping) for each in capabilities)
        }
    if all(isinstance(each.get("schedules"), Mapping) for each in capabilities):
        floors: list[float] = [
            each["schedules"].get("minIntervalMinutes")
            for each in capabilities
            if isinstance(each["schedules"].get("minIntervalMinutes"), int | float)
        ]
        merged["schedules"] = {"minIntervalMinutes": max(floors)} if floors else {}
    limits: list[float] = [
        each["runHistoryLimit"]
        for each in capabilities
        if isinstance(each.get("runHistoryLimit"), int | float)
    ]
    if limits:
        merged["runHistoryLimit"] = min(limits)
    return merged
