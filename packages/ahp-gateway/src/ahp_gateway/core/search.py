"""The fleet's search channel: one search on the surface, one sub-search per node.

`InitializeResult.search` and `createSearch` are the host's to give, and a lone
node cannot give them to a surface behind a gateway: its search would cover
sessions and chats the gateway's own access check (`_check_run_access`) was never
asked about, and its file roots are in its own path space. So the gateway keeps
the channel itself. The surface names an `ahp-search:` channel (client-chosen,
private to its connection, since the registry here is per connection), and the
gateway serves it with the search reducer and its own `serverSeq`.

**Splitting.** The query is split per node and each node is given a search of
its own on a fresh gateway-minted channel over the link it already has (plain
AHP: `createSearch` + `subscribe`, invariant 3):

* `fileNames` / `fileText`: each root names its node (`uris.node_of`, flat places
  aware), and goes to that node unqualified. A root naming no connected node, or
  the virtual root (the list of nodes), is InvalidParams.
* `sessions`: every node that advertises it. A result for a session the
  connection may not see (`_check_run_access`, the one choke point) is dropped.
* `chatMessages`: grouped by the node that owns each chat. Every chat must pass
  the read access check first, else PermissionDenied, and "no such chat" is the
  same answer, so a search cannot be used to probe for chats.
* A kind a node does not advertise is never sent to it.

**Merging.** A node's results are rewritten to the surface's spelling (file URIs
qualified exactly as every other payload is), filtered, and dispatched on the
surface channel as `search/resultsChanged` appends (never empty). Scores pass
through unchanged: every node scores with the same heuristic (ahp-host's 0-100,
comparable across kinds), and a stock host's score is as comparable as the spec
says any host's is; if a node ranks differently the merged order is still only
a hint, as the spec makes it ("clients SHOULD sort").

The lifecycle is the merge of the sub-searches': `running` until every one has
stopped; `failed` with the first node's `ErrorInfo` only if all of them failed;
otherwise `completed`, with `_meta` naming the nodes that failed
(`FAILED_NODES_META_KEY`) and carrying any node's `limitReached` reason and
`_meta.truncated`. `maxResults` goes to each node and is also enforced on the
merged total: reaching it completes the search `limitReached` and closes the
node searches.

**Lifecycle.** `search/queryChanged` from the surface is applied, echoed, and the
search restarts: results the old run had not dispatched are dropped (a node's
frames are ignored until it echoes the new query), a node still named keeps its
sub-search and is sent `search/queryChanged`, a node that drops out is
unsubscribed and one that comes in is opened. The last `unsubscribe` closes every
sub-search on the nodes. There is no grace period to resume in: the search lives
and dies with the surface connection (a `reconnect` is a new connection with
fresh node links, so nothing could resume), and the nodes' own grace covers what
they kept. A search nobody subscribes to is released after `IDLE_RELEASE`, as
ahp-host does.

A node that disconnects mid-search counts as failed. Nodes never arrive
mid-connection (a node coming back bounces the surface), so there is no
"node joined" path.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import count
from typing import Any, Final, Protocol

from ahp_protocol import REDUCERS, AhpError
from ahp_protocol.errors import internal_error, invalid_params
from ahp_protocol.types import AHP_ERROR_CODES

from ahp_gateway.core.node import NodeLink
from ahp_gateway.core.sequence import GatewayClock
from ahp_gateway.core.uris import ChannelOwners, ForeignUriError, is_virtual_root, node_of

__all__ = [
    "FAILED_NODES_META_KEY",
    "IDLE_RELEASE",
    "KINDS",
    "SearchEnv",
    "SearchNode",
    "Searches",
    "advertised_targets",
    "node_targets",
]

_log = logging.getLogger(__name__)

#: Every target kind this protocol version defines, in the order they are advertised.
KINDS: Final = ("fileNames", "fileText", "sessions", "chatMessages")
_FILE_KINDS: Final = frozenset({"fileNames", "fileText"})

#: `SearchLifecycleState` has no field for "some nodes could not search", so the
#: completed lifecycle names them in `_meta` (namespaced, as the spec asks).
FAILED_NODES_META_KEY: Final = "ahp-gateway/failedNodes"

#: Seconds a created search may go unsubscribed (ahp-host's `idle_release`).
IDLE_RELEASE: Final = 60.0
#: Seconds a refused command's reservation is remembered, for a pipelined subscribe.
_REFUSAL_GRACE: Final = 1.0

_PERMISSION_DENIED: Final = AHP_ERROR_CODES["PermissionDenied"]
_ALREADY_EXISTS: Final = AHP_ERROR_CODES["AlreadyExists"]
_NOT_FOUND: Final = AHP_ERROR_CODES["NotFound"]
_INVALID_PARAMS: Final = -32602
_PLAIN_FILE_SCHEMES: Final = frozenset({"file"})
_RUNNING: Final[Mapping[str, Any]] = {"status": "running"}


def node_targets(handshake: Mapping[str, Any]) -> frozenset[str]:
    """The kinds one node's `initialize` result says it can search."""
    search = handshake.get("search")
    targets = search.get("targets") if isinstance(search, Mapping) else None
    if not isinstance(targets, list):
        return frozenset()
    return frozenset(kind for kind in targets if kind in KINDS)


def advertised_targets(handshakes: Iterable[Mapping[str, Any]]) -> list[str] | None:
    """`InitializeResult.search.targets` for the fleet: every kind any node offers.

    Per kind a union, unlike the capabilities that go to one node chosen by the
    session: a search is split across nodes, and a kind is only ever sent to a
    node that offers it, so nothing is promised that the fleet cannot keep. None
    when no node offers any (the field is then omitted).
    """
    offered: set[str] = set()
    for handshake in handshakes:
        offered |= node_targets(handshake)
    return [kind for kind in KINDS if kind in offered] or None


class SearchNode(Protocol):
    """What a search needs of one connected node."""

    @property
    def link(self) -> NodeLink: ...


@dataclass(frozen=True)
class SearchEnv:
    """The connection, as the searches see it: reads and effects, no state of their own.

    Callables rather than the connection itself, so this layer never imports
    the router that wires it, and the values that change over a connection's
    life (the clock a `reconnect` replaces, the principal-dependent places
    layout) are read fresh each time.
    """

    clock: Callable[[], GatewayClock]
    flat_places: Callable[[], bool]
    passthrough_node: Callable[[], str | None]
    nodes: Callable[[], Mapping[str, SearchNode]]
    owners: Callable[[], ChannelOwners]
    #: Whether the surface currently holds a subscription to the channel.
    subscribed: Callable[[str], bool]
    send: Callable[[dict[str, Any]], None]
    client_id: Callable[[], str]
    #: A client's `file:///<node>/...` spelling, read as `ahp-file`.
    alias: Callable[[Any], Any]
    #: Node -> surface and surface -> node, for the node named.
    qualify: Callable[[Any, str], Any]
    unqualify: Callable[[Any, str], Any]
    #: Raises when the connection may not read the session or chat.
    check_access: Callable[[str], None]
    #: Remember the channels a node's payload names as its own.
    learn: Callable[[str, Any], None]


def _error_info(exc: AhpError, kind: str = "searchFailed") -> dict[str, Any]:
    return {"errorType": kind, "errorCode": exc.code, "message": exc.message}


@dataclass(eq=False)
class _Sub:
    """One node's share of a search."""

    node_id: str
    #: The gateway-minted channel on the node's side. Never seen by a surface.
    uri: str
    #: The node-spelled query this sub-search runs (roots unqualified).
    query: dict[str, Any]
    #: What the node was first asked, so a change made while it opened is sent after.
    created_with: dict[str, Any] = field(default_factory=dict)
    #: "opening" until the node's snapshot is in; frames before it are buffered.
    state: str = "opening"
    buffer: list[dict[str, Any]] = field(default_factory=list)
    results: list[Any] = field(default_factory=list)
    lifecycle: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    #: The refusal of the node's `createSearch`/`subscribe`, as raised.
    open_error: AhpError | None = None
    #: A `search/queryChanged` was sent and not yet echoed: what the node sends
    #: until then belongs to the run it replaces.
    awaiting_echo: bool = False

    @property
    def status(self) -> str:
        if self.error is not None:
            return "failed"
        if self.lifecycle is not None and self.lifecycle.get("status") == "completed":
            return "done"
        return "running"


@dataclass(eq=False)
class _Search:
    channel: str
    state: dict[str, Any]
    max_results: int | None = None
    subs: dict[str, _Sub] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    error: AhpError | None = None
    released: bool = False
    subscribed: bool = False
    #: The merged `maxResults` was reached: the node searches are closed.
    capped: bool = False
    idle: asyncio.TimerHandle | None = None
    tasks: set[asyncio.Task[None]] = field(default_factory=set)


class Searches:
    """The searches one surface connection has created."""

    def __init__(
        self, env: SearchEnv, *, limit: int = 8, idle_release: float = IDLE_RELEASE
    ) -> None:
        self.env = env
        #: Concurrent searches per connection; one more is refused at `createSearch`.
        self.limit = limit
        self.idle_release = idle_release
        self._searches: dict[str, _Search] = {}
        #: A node-side channel -> the search and sub-search it belongs to.
        self._by_sub: dict[str, tuple[_Search, _Sub]] = {}
        self._client_seq = count(1)

    # ─── queries ─────────────────────────────────────────────────────────

    def knows(self, channel: str) -> bool:
        """Whether *channel* is one of this connection's searches."""
        return channel in self._searches

    def handles(self, node_channel: str) -> bool:
        """Whether *node_channel* is a sub-search the gateway opened on a node."""
        return node_channel in self._by_sub

    def __len__(self) -> int:
        return sum(1 for s in self._searches.values() if s.error is None and not s.released)

    # ─── createSearch ────────────────────────────────────────────────────

    async def create(self, channel: Any, query: Any) -> dict[str, Any]:
        """Reserve *channel*, split *query* over the nodes and open their searches.

        Everything up to the first `await` runs without yielding, so a
        `subscribe` pipelined behind this command finds the channel reserved
        and waits for the result (`ready`).
        """
        if not isinstance(channel, str) or not channel:
            raise invalid_params("channel is required")
        if not isinstance(query, Mapping):
            raise invalid_params("query is required")
        existing = self._searches.get(channel)
        if (existing is not None and existing.error is None) or (
            self.env.owners().owner_of(channel) is not None
        ):
            raise AhpError(_ALREADY_EXISTS, f"Channel already in use: {channel}")
        if len(self) >= self.limit:
            raise AhpError(
                _PERMISSION_DENIED,
                f"Too many concurrent searches (this gateway allows {self.limit} per connection);"
                " unsubscribe from one first",
            )
        search = _Search(
            channel, {"query": dict(query), "results": [], "lifecycle": dict(_RUNNING)}
        )
        search.max_results = _max_results(query)
        self._searches[channel] = search
        try:
            plan = self._split(query)
            subs = [self._new_sub(node_id, sub_query) for node_id, sub_query in plan.items()]
            search.subs = {sub.node_id: sub for sub in subs}
            await asyncio.gather(*(self._open_sub(search, sub) for sub in subs))
            failures = [sub.open_error for sub in subs if sub.open_error is not None]
            if len(failures) == len(subs):
                # Every node refused the command itself: the surface's command fails the
                # same way (a root a node will not search is PermissionDenied there too).
                raise failures[0]
        except BaseException as exc:
            search.error = (
                exc
                if isinstance(exc, AhpError)
                else internal_error("the search could not be created")
            )
            self._release_reservation(search)
            raise
        finally:
            search.ready.set()
        if search.released:
            return {}
        loop = asyncio.get_running_loop()
        search.idle = loop.call_later(self.idle_release, self._idle_expired, search)
        self._reconcile(search)
        return {}

    def _release_reservation(self, search: _Search) -> None:
        """Close what the failed command opened; keep the name for a pipelined subscribe."""
        for sub in list(search.subs.values()):
            self._close_sub(sub)
        search.released = True
        asyncio.get_running_loop().call_later(_REFUSAL_GRACE, self._expire, search)

    def _expire(self, search: _Search) -> None:
        if self._searches.get(search.channel) is search:
            del self._searches[search.channel]

    # ─── splitting ───────────────────────────────────────────────────────

    def _split(self, raw_query: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """The node-spelled query each node is to run, in node order.

        Raises InvalidParams for a query no node can take, and PermissionDenied
        for a chat the connection may not search.
        """
        query = self.env.alias(dict(raw_query))
        if not isinstance(query.get("text"), str):
            raise invalid_params("query.text must be a string")
        targets = query.get("targets")
        if not isinstance(targets, list) or not targets:
            raise invalid_params("query.targets must name at least one target")
        nodes = self.env.nodes()
        offered = {node_id: node_targets(node.link.handshake) for node_id, node in nodes.items()}
        plan: dict[str, list[dict[str, Any]]] = {}
        for target in targets:
            kind = target.get("kind") if isinstance(target, Mapping) else None
            if kind not in KINDS or not any(kind in kinds for kinds in offered.values()):
                raise invalid_params(f"search target {kind!r} is not offered by this gateway")
            if kind in _FILE_KINDS:
                self._split_files(target, kind, offered, plan)
            elif kind == "sessions":
                for node_id, kinds in offered.items():
                    if kind in kinds:
                        plan.setdefault(node_id, []).append(dict(target))
            else:
                self._split_chats(target, kind, offered, plan)
        shared = {key: value for key, value in query.items() if key != "targets"}
        return {node_id: {**shared, "targets": parts} for node_id, parts in plan.items()}

    def _split_files(
        self,
        target: Mapping[str, Any],
        kind: str,
        offered: Mapping[str, frozenset[str]],
        plan: dict[str, list[dict[str, Any]]],
    ) -> None:
        roots = target.get("roots")
        if not isinstance(roots, list) or not roots:
            raise invalid_params(f"a {kind} target needs at least one root")
        by_node: dict[str, list[str]] = {}
        for root in roots:
            node_id = self._node_of_root(root)
            if kind not in offered[node_id]:
                raise invalid_params(f"{root} is on a node that cannot search {kind}")
            try:
                local = self.env.unqualify(root, node_id)
            except ForeignUriError as exc:
                raise invalid_params(str(exc)) from exc
            by_node.setdefault(node_id, []).append(local)
        for node_id, local_roots in by_node.items():
            plan.setdefault(node_id, []).append({**target, "roots": local_roots})

    def _node_of_root(self, root: Any) -> str:
        if not isinstance(root, str):
            raise invalid_params("a root must be a URI string")
        if is_virtual_root(root):
            raise invalid_params("the list of nodes cannot be searched; name a folder on one node")
        node_id = node_of(root, flat=self.env.flat_places())
        if node_id is None:
            passthrough = self.env.passthrough_node()
            scheme = root.partition(":")[0].lower()
            if passthrough is None or scheme not in _PLAIN_FILE_SCHEMES:
                raise invalid_params(f"{root} names no node on this connection")
            node_id = passthrough
        if node_id not in self.env.nodes():
            raise invalid_params(f"no node {node_id!r} is available to this connection")
        return node_id

    def _split_chats(
        self,
        target: Mapping[str, Any],
        kind: str,
        offered: Mapping[str, frozenset[str]],
        plan: dict[str, list[dict[str, Any]]],
    ) -> None:
        chats = target.get("chats")
        if not isinstance(chats, list) or not chats or not all(isinstance(c, str) for c in chats):
            raise invalid_params("a chatMessages target needs at least one chat URI")
        by_node: dict[str, list[str]] = {}
        for chat in chats:
            # One answer for "forbidden", "unknown" and "its node is gone", so a
            # search cannot be used to learn which chats exist.
            denied = AhpError(_PERMISSION_DENIED, f"Not permitted to search chat {chat}")
            try:
                self.env.check_access(chat)
            except AhpError:
                raise denied from None
            owner = self.env.owners().owner_of(chat)
            if owner is None or owner not in self.env.nodes():
                raise denied
            if kind not in offered[owner]:
                raise invalid_params(f"{chat} is on a node that cannot search chat messages")
            by_node.setdefault(owner, []).append(chat)
        for node_id, owned in by_node.items():
            plan.setdefault(node_id, []).append({**target, "chats": owned})

    # ─── sub-searches ────────────────────────────────────────────────────

    def _new_sub(self, node_id: str, query: dict[str, Any]) -> _Sub:
        sub = _Sub(node_id, f"ahp-search:/gateway-{uuid.uuid4().hex}", query)
        sub.created_with = query
        return sub

    async def _open_sub(self, search: _Search, sub: _Sub) -> None:
        """`createSearch` and `subscribe` on the node; what fails marks only this node."""
        node = self.env.nodes().get(sub.node_id)
        self._by_sub[sub.uri] = (search, sub)
        try:
            if node is None:
                raise AhpError(-32008, f"node {sub.node_id!r} is not connected")
            await node.link.request("createSearch", {"channel": sub.uri, "query": sub.query})
            result = await node.link.request("subscribe", {"channel": sub.uri})
            snapshot = result.get("snapshot") if isinstance(result, Mapping) else None
            if not isinstance(snapshot, Mapping):
                raise AhpError(-32603, f"node {sub.node_id!r} did not return the search")
        except asyncio.CancelledError:
            self._close_sub(sub)
            raise
        except Exception as exc:
            failure = (
                exc if isinstance(exc, AhpError) else internal_error(f"{type(exc).__name__}: {exc}")
            )
            _log.warning(
                "search %s: node %s could not search: %r", search.channel, sub.node_id, exc
            )
            sub.open_error, sub.error = failure, _error_info(failure)
            self._close_sub(sub)
            return
        if search.released or sub.state == "closed":
            self._close_sub(sub)
            return
        self._take_snapshot(search, sub, snapshot)

    def _take_snapshot(self, search: _Search, sub: _Sub, snapshot: Mapping[str, Any]) -> None:
        """The node's state at subscribe, then what it streamed meanwhile.

        All in one step with no await, so no frame lands between the two.
        """
        from_seq = snapshot.get("fromSeq")
        floor = from_seq if isinstance(from_seq, int) else -1
        buffered, sub.buffer = sub.buffer, []
        sub.state = "live"
        if sub.query != sub.created_with:
            # The query changed while the node was opening: what it holds, and
            # what it streamed, belongs to the old one.
            self._send_query(sub)
            return
        state = snapshot.get("state")
        if isinstance(state, Mapping):
            results = state.get("results")
            if isinstance(results, list) and results:
                self._on_results(search, sub, results, replace=False)
            lifecycle = state.get("lifecycle")
            if isinstance(lifecycle, Mapping):
                self._on_lifecycle(search, sub, lifecycle)
        for envelope in buffered:
            seq = envelope.get("serverSeq")
            if isinstance(seq, int) and seq <= floor:
                continue
            self._apply(search, sub, envelope)

    def _send_query(self, sub: _Sub) -> None:
        node = self.env.nodes().get(sub.node_id)
        if node is None:
            return
        sub.awaiting_echo = True
        node.link.notify(
            "dispatchAction",
            {
                "channel": sub.uri,
                "clientSeq": next(self._client_seq),
                "action": {"type": "search/queryChanged", "query": sub.query},
            },
        )

    def _close_sub(self, sub: _Sub) -> None:
        """Unsubscribe the node's search, which releases it there."""
        self._by_sub.pop(sub.uri, None)
        was = sub.state
        sub.state = "closed"
        node = self.env.nodes().get(sub.node_id)
        if node is not None and was != "closed":
            node.link.notify("unsubscribe", {"channel": sub.uri})

    # ─── node -> surface ─────────────────────────────────────────────────

    def on_action(self, node_channel: str, envelope: Mapping[str, Any]) -> None:
        """One action a node sent on one of its sub-searches."""
        entry = self._by_sub.get(node_channel)
        if entry is None:
            return
        search, sub = entry
        if sub.state == "opening":
            sub.buffer.append(dict(envelope))
            return
        self._apply(search, sub, envelope)

    def _apply(self, search: _Search, sub: _Sub, envelope: Mapping[str, Any]) -> None:
        if search.released or sub.state != "live":
            return
        action = envelope.get("action")
        if not isinstance(action, Mapping):
            return
        kind = action.get("type")
        if "rejectionReason" in envelope:
            if sub.awaiting_echo:
                sub.awaiting_echo = False
                sub.error = {
                    "errorType": "invalidQuery",
                    "message": str(envelope["rejectionReason"]),
                }
                self._reconcile(search)
            return
        if sub.awaiting_echo:
            # Still the run the new query replaces; its echo ends that.
            if kind == "search/queryChanged":
                sub.awaiting_echo = False
            return
        if kind == "search/resultsChanged":
            results = action.get("results")
            if isinstance(results, list):
                self._on_results(search, sub, results, replace=action.get("replace") is True)
        elif kind == "search/lifecycleChanged":
            lifecycle = action.get("lifecycle")
            if isinstance(lifecycle, Mapping):
                self._on_lifecycle(search, sub, lifecycle)

    def _on_results(self, search: _Search, sub: _Sub, results: list[Any], *, replace: bool) -> None:
        kept = self._admit_results(sub, results)
        if replace:
            sub.results = kept
            self._republish(search)
            return
        limit = search.max_results
        room = None if limit is None else max(limit - self._total(search), 0)
        take = kept if room is None else kept[:room]
        if take:
            sub.results.extend(take)
            self._emit(search, {"type": "search/resultsChanged", "results": take})
        if limit is not None and self._total(search) >= limit:
            self._cap(search)

    def _admit_results(self, sub: _Sub, results: list[Any]) -> list[Any]:
        """Surface spelling, and only what the connection may see."""
        qualified = self.env.qualify(results, sub.node_id)
        kept: list[Any] = []
        for result in qualified:
            if not isinstance(result, Mapping):
                continue
            if result.get("kind") in ("session", "chatMessage"):
                resource = result.get("resource")
                if not isinstance(resource, str):
                    continue
                try:
                    self.env.check_access(resource)
                except AhpError:
                    continue
                self.env.learn(sub.node_id, result)
            kept.append(dict(result))
        return kept

    def _on_lifecycle(self, search: _Search, sub: _Sub, lifecycle: Mapping[str, Any]) -> None:
        status = lifecycle.get("status")
        if status == "failed":
            error = lifecycle.get("error")
            sub.error = (
                dict(error)
                if isinstance(error, Mapping)
                else {"errorType": "searchFailed", "message": "the search failed"}
            )
            sub.lifecycle = dict(lifecycle)
        elif status == "completed":
            sub.error, sub.lifecycle = None, dict(lifecycle)
        elif status == "running":
            sub.error, sub.lifecycle = None, None
        else:
            return
        self._reconcile(search)

    def node_dropped(self, node_id: str) -> None:
        """A node's link closed: its share of every search has failed."""
        for search in list(self._searches.values()):
            sub = search.subs.get(node_id)
            if sub is None or search.released or sub.state == "closed":
                continue
            self._by_sub.pop(sub.uri, None)
            sub.state = "closed"
            if sub.status == "done":
                # Its results are already in; nothing was lost by it leaving.
                continue
            _log.warning("search %s: node %s disconnected", search.channel, node_id)
            sub.error = {
                "errorType": "nodeUnavailable",
                "message": f"node {node_id!r} disconnected during the search",
            }
            self._reconcile(search)

    # ─── surface side ────────────────────────────────────────────────────

    def _total(self, search: _Search) -> int:
        return sum(len(sub.results) for sub in search.subs.values())

    def _merged(self, search: _Search) -> list[Any]:
        merged = [result for sub in search.subs.values() for result in sub.results]
        limit = search.max_results
        return merged if limit is None else merged[:limit]

    def _republish(self, search: _Search) -> None:
        """A node replaced its results: replace the merged list with the new merge."""
        self._emit(
            search,
            {"type": "search/resultsChanged", "results": self._merged(search), "replace": True},
        )
        limit = search.max_results
        if limit is not None and self._total(search) >= limit:
            self._cap(search)

    def _cap(self, search: _Search) -> None:
        """`maxResults` reached across the nodes: stop them all."""
        if search.capped:
            return
        search.capped = True
        for sub in search.subs.values():
            self._close_sub(sub)
        self._reconcile(search)

    def _reconcile(self, search: _Search) -> None:
        """Dispatch the merged lifecycle if it is not the one the surface holds."""
        if search.released:
            return
        subs = list(search.subs.values())
        desired: dict[str, Any]
        failed = [sub for sub in subs if sub.status == "failed"]
        done = [sub for sub in subs if sub.status == "done"]
        if search.capped:
            desired = {"status": "completed", "reason": "limitReached"}
        elif any(sub.status == "running" for sub in subs) or not subs:
            desired = dict(_RUNNING)
        elif len(failed) == len(subs):
            desired = {"status": "failed", "error": failed[0].error}
        else:
            reasons = [(sub.lifecycle or {}).get("reason") for sub in done]
            limited = any(reason == "limitReached" for reason in reasons)
            desired = {"status": "completed", "reason": "limitReached" if limited else "exhausted"}
        if desired["status"] == "completed":
            meta: dict[str, Any] = {}
            for sub in done:
                lifecycle_meta = (sub.lifecycle or {}).get("_meta")
                truncated = lifecycle_meta.get("truncated") if lifecycle_meta else None
                if truncated is not None:
                    meta["truncated"] = truncated
                    break
            if failed:
                meta[FAILED_NODES_META_KEY] = [sub.node_id for sub in failed]
            if meta:
                desired["_meta"] = meta
        if search.state.get("lifecycle") == desired:
            return
        if desired["status"] == "completed" and "_meta" in desired:
            _log.warning(
                "search %s completed with %s",
                search.channel,
                dict(desired["_meta"]),
            )
        self._emit(search, {"type": "search/lifecycleChanged", "lifecycle": desired})

    def _emit(
        self,
        search: _Search,
        action: dict[str, Any],
        *,
        origin: Mapping[str, Any] | None = None,
    ) -> None:
        """Apply *action* to the surface's state and, if it is subscribed, send it."""
        search.state = REDUCERS["search"](search.state, action)
        if not self.env.subscribed(search.channel):
            return
        params: dict[str, Any] = {
            "channel": search.channel,
            "action": action,
            "serverSeq": self.env.clock().tick(),
        }
        if origin is not None:
            params["origin"] = dict(origin)
        self.env.send({"jsonrpc": "2.0", "method": "action", "params": params})

    async def subscribe(self, channel: str) -> dict[str, Any]:
        """The search's snapshot. The caller records the subscription at once, with no await.

        A `subscribe` pipelined behind its `createSearch` waits for the command
        to finish, and fails with its error if it did.
        """
        search = self._searches.get(channel)
        if search is None:
            raise AhpError(_NOT_FOUND, f"No such search: {channel}")
        await search.ready.wait()
        if search.error is not None:
            raise search.error
        if search.released:
            raise AhpError(_NOT_FOUND, f"No such search: {channel}")
        search.subscribed = True
        if search.idle is not None:
            search.idle.cancel()
            search.idle = None
        return {
            "resource": channel,
            "state": search.state,
            "fromSeq": self.env.clock().current,
        }

    def unsubscribed(self, channel: str) -> None:
        """The last (only) unsubscribe stops the search and frees the channel."""
        self.release(channel)

    def release(self, channel: str) -> None:
        search = self._searches.pop(channel, None)
        if search is None:
            return
        self._stop(search)

    def _stop(self, search: _Search) -> None:
        search.released = True
        if search.idle is not None:
            search.idle.cancel()
            search.idle = None
        for sub in list(search.subs.values()):
            self._close_sub(sub)

    def _idle_expired(self, search: _Search) -> None:
        search.idle = None
        if not search.subscribed and self._searches.get(search.channel) is search:
            _log.info("search %s released: never subscribed", search.channel)
            self.release(search.channel)

    def close(self) -> None:
        """The surface connection is closing: let each node release its share now.

        The links close right after, but a node keeps a search whose connection
        dropped for its own grace period; telling it is what frees the work.
        """
        for search in list(self._searches.values()):
            self._stop(search)
            for task in list(search.tasks):
                task.cancel()
        self._searches.clear()
        self._by_sub.clear()

    # ─── changing the query ──────────────────────────────────────────────

    def dispatch(self, params: Mapping[str, Any]) -> str | None:
        """A surface's `dispatchAction` on a search: applied, or why it is refused."""
        search = self._searches.get(str(params.get("channel")))
        if search is None or search.released or search.error is not None:
            return "that channel does not hold a live search"
        action = params.get("action")
        action = action if isinstance(action, Mapping) else {}
        if action.get("type") != "search/queryChanged":
            return f"{action.get('type')} is dispatched by the gateway"
        query = action.get("query")
        if not isinstance(query, Mapping) or not isinstance(query.get("text"), str):
            return "query is not a valid SearchQuery"
        if not isinstance(query.get("targets"), list):
            return "query is not a valid SearchQuery"
        if not search.ready.is_set():
            return "the search is not ready"
        self._change_query(search, action, params)
        return None

    def _change_query(
        self, search: _Search, action: Mapping[str, Any], params: Mapping[str, Any]
    ) -> None:
        """Apply `search/queryChanged`, echo it, and restart the search.

        Synchronous end to end: nothing the old run sends can slip between the
        change and the replacement, and the first search action after the echo
        is `resultsChanged` with `replace: true`, as the spec requires.
        """
        query = action["query"]
        origin = {"clientId": self.env.client_id(), "clientSeq": params.get("clientSeq")}
        self._emit(search, dict(action), origin=origin)
        search.max_results = _max_results(query)
        search.capped = False
        try:
            plan = self._split(query)
        except AhpError as exc:
            for sub in list(search.subs.values()):
                self._close_sub(sub)
            search.subs.clear()
            self._emit(search, {"type": "search/resultsChanged", "results": [], "replace": True})
            kind = "invalidQuery" if exc.code == _INVALID_PARAMS else "permissionDenied"
            self._emit(
                search,
                {
                    "type": "search/lifecycleChanged",
                    "lifecycle": {"status": "failed", "error": _error_info(exc, kind)},
                },
            )
            return
        for node_id, sub in list(search.subs.items()):
            if node_id not in plan:
                self._close_sub(sub)
                del search.subs[node_id]
                continue
            sub.query = plan[node_id]
            sub.results, sub.lifecycle, sub.error = [], None, None
            if sub.state == "live":
                self._send_query(sub)
            elif sub.state == "closed":
                # Failed (its node dropped, or was refused, or was capped): ask again.
                del search.subs[node_id]
        for node_id, sub_query in plan.items():
            if node_id in search.subs:
                continue
            sub = self._new_sub(node_id, sub_query)
            search.subs[node_id] = sub
            self._spawn(search, self._open_later(search, sub))
        self._emit(search, {"type": "search/resultsChanged", "results": [], "replace": True})
        self._reconcile(search)

    async def _open_later(self, search: _Search, sub: _Sub) -> None:
        await self._open_sub(search, sub)
        self._reconcile(search)

    def _spawn(self, search: _Search, coroutine: Any) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coroutine)
        search.tasks.add(task)
        task.add_done_callback(search.tasks.discard)


def _max_results(query: Mapping[str, Any]) -> int | None:
    value = query.get("maxResults")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None
