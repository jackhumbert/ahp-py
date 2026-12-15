"""The sequencer: authoritative state, ordering, replay and fan-out.

Total ordering is a protocol guarantee, so it is enforced structurally rather
than hoped for. Everything that could break it happens inside **one** critical
section, in this order:

    apply the reducer -> assign serverSeq -> append to the replay log
                      -> enqueue to every subscriber

The reducer runs *before* the sequence number is taken, so a reducer that
raises cannot consume one: a burnt `serverSeq` would be missing from the log
forever, and replay above a `Snapshot.fromSeq` could never fill the hole.

``serverSeq`` is a single **host-global** monotonic counter -- not per-channel
and not per-connection. ``reconnect`` carries exactly one scalar
``lastSeenServerSeq`` covering every subscription, which a per-channel counter
could not answer.

Fan-out is an enqueue, never a send: each connection owns a queue drained by a
single writer task. The one existing third-party host loops over connections
calling an unawaited ``send``, which can deliver envelopes out of order and
break every client mirror -- ordering *is* the correctness model here.

**The replay log is budgeted per channel, not globally.** One shared buffer
looks equivalent and is not: a terminal streaming output at fifty frames a
second exhausts a 4096-entry global buffer in about eighty seconds, after which
*every* channel's ``reconnect`` degrades to a full snapshot -- including a chat
that produced no traffic at all. One noisy channel would deny replay to all the
quiet ones. So each channel keeps its own bounded log and its own eviction
watermark, and a client's ability to replay is decided per channel.

Not implemented, deliberately: ``SubscriptionDeliveryOptions.maxLatencyMs``.
It is the protocol's own coalescing knob, but no in-tree client sends it -- VS
Code's ``subscribe()`` transmits ``{channel}`` and nothing else -- and honouring
it means buffering on the path that carries the ordering guarantee. It is listed
in ``docs/roadmap.md`` §5 rather than guessed at here.

**Redaction** (`redact`) rewrites a channel's state after the fact, so replay
must never hand back what it removed. The channel's log is dropped and its
eviction watermark raised to the redaction's ``serverSeq``: a client below it
gets a snapshot (the redacted state, ``fromSeq`` at or above the redaction),
and the redaction envelope itself is delivered only to subscribers the caller
selects. Those who were not sent it are *owed* a snapshot on their next
reconnect, since their mirror still holds the original.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from ahp_protocol.ext.agent_update import is_agent_update_action
from ahp_protocol.reducers import REDUCERS

from ahp_host.core.agent_updates import accepts_agent_updates
from ahp_host.core.redaction import RedactionError
from ahp_host.core.seq import InMemorySequence, SequenceAllocator

__all__ = ["ChannelView", "Sequencer", "Subscriber", "SubscriptionObserver"]

_log = logging.getLogger(__name__)


class Subscriber(Protocol):
    """A connection, from the sequencer's point of view."""

    client_id: str

    def enqueue(self, message: Mapping[str, Any]) -> None:
        """Queue an outbound message. MUST NOT block and MUST NOT reorder."""


class ChannelView(Protocol):
    """What one subscriber is allowed to see of a shared channel.

    A channel has one state and one log, so a channel whose contents belong to
    different people (the automation catalogue) cannot be partitioned by who
    may subscribe. A view is asked, per subscriber, for the state it may have
    and for each envelope it may be sent. Both MUST be pure and cheap: they run
    inside the sequencer's critical section.
    """

    def state(self, subscriber: Subscriber, state: Any) -> Any:
        """The part of *state* this subscriber may see."""

    def delivers(self, subscriber: Subscriber, envelope: Mapping[str, Any]) -> bool:
        """Whether this subscriber may be sent (or replayed) *envelope*."""


class SubscriptionObserver(Protocol):
    """Told when a channel gains its first subscriber, or loses its last.

    Some channels are only worth *doing work for* while somebody is watching --
    a resource watch should not hold a filesystem watcher open for nobody. The
    edges are what matter, so these fire on the transitions, not on every
    subscribe.
    """

    def channel_observed(self, channel: str) -> None:
        """The channel went from zero subscribers to one."""

    def channel_unobserved(self, channel: str) -> None:
        """The channel went from one subscriber to zero."""


class Sequencer:
    def __init__(
        self,
        *,
        replay_limit: int = 1024,
        allocator: SequenceAllocator | None = None,
        observer: SubscriptionObserver | None = None,
        owed_ttl: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = asyncio.Lock()
        self._allocator = allocator or InMemorySequence()
        # Seeded from the allocator, NOT from zero. A durable allocator knows
        # the high-water mark from before the restart, and starting at zero
        # throws that away at exactly the moment it exists to help: the epoch
        # check below compares `lastSeenServerSeq` against this number, so
        # until the first publish every reconnecting client looks like it came
        # from a previous epoch and is sent full snapshots -- the precise cost
        # `core/seq.py` was written to avoid. It also made `fromSeq` a lie,
        # reporting 0 for a snapshot taken at 3000.
        self._seq = self._allocator.current()
        self._states: dict[str, Any] = {}
        #: channel URI -> reducer name, recorded when the channel is created.
        self._reducers: dict[str, str] = {}
        #: Channel -> reducer function, for a channel whose reducer is not in
        #: `REDUCERS` (`register_private_channel`). Such a channel keeps no
        #: replay log.
        self._private_reducers: dict[str, Callable[[Any, Mapping[str, Any]], Any]] = {}
        #: Per channel, so a chatty one cannot evict a quiet one's history.
        self._replay_limit = replay_limit
        self._log: dict[str, deque[dict[str, Any]]] = {}
        #: Per channel, the highest `serverSeq` its log has dropped. A client
        #: at or above this can still be replayed; below it, only a snapshot
        #: can tell the truth.
        self._evicted_through: dict[str, int] = {}
        self._subscribers: dict[str, set[Subscriber]] = {}
        #: Channel -> what each subscriber may see of it (`ChannelView`).
        self._views: dict[str, ChannelView] = {}
        # channel -> {client id -> expiry}: clients that were subscribed when a
        # redaction was published but were not sent it (stock clients). Their
        # mirror still holds the original, so their next reconnect must get a
        # snapshot even if their lastSeenServerSeq (advanced by other channels'
        # traffic, serverSeq is host-global) is above the redaction.
        #
        # The expiry is None while the client is connected and becomes
        # `now + owed_ttl` when its connection closes (`unsubscribe_all`): a
        # client that never comes back must not pin an entry forever, so the set
        # is bounded by the connected clients plus those that left within the
        # last `owed_ttl` seconds -- the host's reconnect window. A client that
        # returns later than that has been forgotten and gets the normal replay
        # answer; the redaction's replay cut (`_evicted_through`) still covers
        # every client whose cursor is below the redaction.
        #
        # Keyed by client id because that is all a `reconnect` carries: it has
        # no credential, so the host cannot tell two connections asserting the
        # same id apart, and one of them resubscribing clears the debt for the
        # id. Not fixable here; `Policy.authorize_connection` is where identity
        # is decided.
        self._snapshot_owed: dict[str, dict[str, float | None]] = {}
        self._owed_ttl = owed_ttl
        self._clock = clock
        #: Settable after construction so a host can register itself, which it
        #: cannot do while it is still building its own sequencer.
        self.observer = observer

    @property
    def channel_count(self) -> int:
        """How many channels hold state. A liveness number, not a metric."""
        return len(self._states)

    @property
    def server_seq(self) -> int:
        """The current global sequence. Read-only outside the critical section."""
        return self._seq

    # ─── state registration ──────────────────────────────────────────────

    async def register_channel(self, uri: str, initial_state: Any, reducer: str) -> None:
        """Create a channel's authoritative state and bind its reducer.

        The reducer is recorded here rather than derived from the URI scheme.
        Session and chat URIs are **client-chosen and opaque**: VS Code uses
        ``<provider>:/<uuid>`` for sessions and
        ``ahp-chat://<chatId>/<base64 session uri>`` for chats, neither of which
        matches the ``ahp-session:`` / ``ahp-chat:`` forms the spec's examples
        use. Routing on the scheme silently applies no reducer at all, so the
        host's state freezes at the snapshot while it keeps broadcasting actions
        -- every client then diverges immediately, with nothing to notice it.
        """
        if reducer not in REDUCERS:
            raise ValueError(f"unknown reducer {reducer!r}")
        async with self._lock:
            if uri in self._states:
                # A backstop, not the gate. Every command that lets a client
                # name a channel refuses a collision itself, with a proper
                # `SessionAlreadyExists`; this catches the case where one of
                # them stops doing so. `createSession` did stop -- it checked
                # only its own session map -- and silently overwrote whatever
                # channel the client named, `ahp-root://` included.
                #
                # Surfaces as -32603, which is the right shape for "the host
                # has a bug", and the wrong shape for a client error. If a
                # client ever sees this, the guard above it is missing.
                raise ValueError(f"channel already registered: {uri!r}")
            self._states[uri] = initial_state
            self._reducers[uri] = reducer

    async def register_private_channel(
        self,
        uri: str,
        initial_state: Any,
        reducer: Callable[[Any, Mapping[str, Any]], Any],
        *,
        name: str,
    ) -> None:
        """Create a channel bound to a reducer that is not in `REDUCERS`.

        For an extension's channel (`ext-model-responses`) that a peer binds to
        the channel it created, never by URI scheme. The channel keeps **no
        replay log** -- an extension may promise to keep nothing once it is
        released -- and the caller must keep it out of `reconnect`. *name* is
        what :meth:`reducer_of` reports.
        """
        async with self._lock:
            if uri in self._states:
                raise ValueError(f"channel already registered: {uri!r}")
            self._states[uri] = initial_state
            self._reducers[uri] = name
            self._private_reducers[uri] = reducer

    def set_view(self, uri: str, view: ChannelView) -> None:
        """Filter what each subscriber of *uri* is sent, replayed and snapshotted."""
        self._views[uri] = view

    def _visible_state(self, subscriber: Subscriber | None, uri: str) -> Any:
        state = self._states[uri]
        view = self._views.get(uri)
        if view is None or subscriber is None:
            return state
        return view.state(subscriber, state)

    def _may_receive(
        self, subscriber: Subscriber | None, uri: str, envelope: Mapping[str, Any]
    ) -> bool:
        # An extension action goes only to a peer that opted in, live and in a replay: a stock
        # client must never receive an action it does not know.
        if is_agent_update_action(envelope.get("action")) and not accepts_agent_updates(subscriber):
            return False
        view = self._views.get(uri)
        if view is None or subscriber is None:
            return True
        try:
            return view.delivers(subscriber, envelope)
        except Exception:
            # Inside the critical section: a raise must not wedge the host. And
            # a view that cannot decide has not decided to allow.
            _log.exception("channel view failed on %s", uri)
            return False

    async def drop_channel(self, uri: str) -> None:
        async with self._lock:
            self._states.pop(uri, None)
            self._reducers.pop(uri, None)
            self._private_reducers.pop(uri, None)
            self._subscribers.pop(uri, None)
            self._log.pop(uri, None)
            self._evicted_through.pop(uri, None)
            self._snapshot_owed.pop(uri, None)

    def channels(self, reducer: str | None = None) -> list[str]:
        """Registered channel URIs in registration order, optionally of one reducer.

        The public enumeration: callers ask by reducer, never by scheme
        (invariant 15).
        """
        return [uri for uri, name in self._reducers.items() if reducer is None or name == reducer]

    def has_channel(self, uri: str) -> bool:
        return uri in self._states

    def state_of(self, uri: str) -> Any:
        return self._states.get(uri)

    def reducer_of(self, uri: str) -> str | None:
        """Which reducer a channel is bound to, or ``None`` if unregistered.

        The only correct way to ask "is this a chat channel?". Classifying by URI
        scheme happens to work for channels this host mints, and breaks the
        moment a client names one -- which is the normal case for sessions,
        chats and terminals alike.
        """
        return self._reducers.get(uri)

    # ─── the critical section ────────────────────────────────────────────

    async def publish(
        self,
        channel: str,
        action: Mapping[str, Any],
        *,
        origin: Mapping[str, Any] | None = None,
        rejection_reason: str | None = None,
    ) -> dict[str, Any] | None:
        """Sequence, apply, log and fan out one action.

        Returns the envelope that was broadcast, or ``None`` when the channel
        does not exist -- the spec requires a host to **silently ignore** an
        action on an unknown channel, with no echo.
        """
        async with self._lock:
            if channel not in self._states:
                return None

            # Reduce FIRST, against a candidate state, and only then take a
            # sequence number. A reducer that raises must not consume a
            # serverSeq: the number would be gone from the log forever, and
            # `Snapshot.fromSeq` replay -- which assumes the log is contiguous
            # above the snapshot -- could never fill the hole. Every client
            # that reconnected across it would silently miss the gap.
            #
            # A fault is turned into a rejection rather than propagated. The
            # inbound path treats a malformed action from an untrusted peer as
            # a protocol error, not as grounds to drop the connection.
            next_state = self._states[channel]
            if rejection_reason is None:
                reducer_name = self._reducers.get(channel)
                if reducer_name is not None:
                    try:
                        reduce = self._private_reducers.get(channel) or REDUCERS[reducer_name]
                        next_state = reduce(next_state, action)
                    except Exception as exc:
                        _log.exception("reducer failed on %s", channel)
                        rejection_reason = f"reducer error: {type(exc).__name__}: {exc}"
                        next_state = self._states[channel]

            self._seq = self._allocator.next()
            envelope: dict[str, Any] = {
                "channel": channel,
                "action": dict(action),
                "serverSeq": self._seq,
            }
            if origin is not None:
                envelope["origin"] = dict(origin)
            if rejection_reason is not None:
                envelope["rejectionReason"] = rejection_reason

            # A rejected action is echoed so the client can revert its
            # optimistic prediction, but it is NOT applied.
            self._states[channel] = next_state
            self._append(channel, envelope)

            message = {"jsonrpc": "2.0", "method": "action", "params": envelope}
            for subscriber in self._subscribers.get(channel, ()):
                if self._may_receive(subscriber, channel, envelope):
                    subscriber.enqueue(message)

            return envelope

    async def redact(
        self,
        channel: str,
        action: Mapping[str, Any],
        transform: Callable[[Any], Any],
        *,
        deliver: Callable[[Subscriber], bool],
    ) -> dict[str, Any] | None:
        """Rewrite a channel's state, sequence *action* for it, and cut its replay.

        *transform* maps the current state to the redacted one; it runs before
        a number is taken, so a raise consumes no ``serverSeq`` and leaves state
        and log untouched (invariant 7). Returning the state unchanged (the
        same object) is treated as a raise: :class:`RedactionError`, nothing
        consumed, delivered or owed. *deliver* picks the subscribers that
        understand *action*; the others are owed a snapshot instead.

        Returns the envelope, or ``None`` when the channel does not exist.
        """
        async with self._lock:
            if channel not in self._states:
                return None
            current = self._states[channel]
            next_state = transform(current)
            if next_state is current:
                # The transform found nothing to change (the target went away
                # between the caller's check and this lock). Sequencing it would
                # consume a serverSeq, cut replay and owe snapshots for a no-op
                # that nothing could audit truthfully (invariant 7).
                raise RedactionError(f"target not found: redacting {channel} changed nothing")
            self._prune_owed()

            self._seq = self._allocator.next()
            envelope: dict[str, Any] = {
                "channel": channel,
                "action": dict(action),
                "serverSeq": self._seq,
            }
            self._states[channel] = next_state

            # Replay truncation (see the redaction ADR). Every logged action at
            # or below this seq may carry the original content -- deltas,
            # responsePart, toolCall*, the turnStarted message -- so no client
            # may be replayed across it. A client below it gets a snapshot:
            # the redacted state with fromSeq >= this seq, so Snapshot.fromSeq
            # ordering (invariant 8) holds by construction. Actions after it
            # are logged as usual and reduce onto the redacted state. The
            # redaction envelope itself is not logged: the snapshot covers it.
            self._log.pop(channel, None)
            self._evicted_through[channel] = self._seq

            message = {"jsonrpc": "2.0", "method": "action", "params": envelope}
            for subscriber in self._subscribers.get(channel, ()):
                if deliver(subscriber):
                    subscriber.enqueue(message)
                else:
                    self._snapshot_owed.setdefault(channel, {})[subscriber.client_id] = None
            return envelope

    def _append(self, channel: str, envelope: dict[str, Any]) -> None:
        """Add to the channel's replay log, recording anything it pushes out.

        A `deque` with a `maxlen` discards silently, and a silently discarded
        envelope is indistinguishable from one that never happened -- which
        would let `replay` claim a client is up to date across a hole. So the
        eviction is watched for and its sequence number kept.
        """
        if channel in self._private_reducers:
            return
        entries = self._log.get(channel)
        if entries is None:
            entries = self._log[channel] = deque(maxlen=self._replay_limit)
        if len(entries) == self._replay_limit:
            self._evicted_through[channel] = entries[0]["serverSeq"]
        entries.append(envelope)

    async def notify(self, channel: str, method: str, params: Mapping[str, Any]) -> None:
        """Send a protocol notification to a channel's subscribers.

        Unlike actions these are ephemeral: they carry no ``serverSeq`` and are
        never replayed on reconnect (the client re-fetches instead).
        """
        async with self._lock:
            message = {"jsonrpc": "2.0", "method": method, "params": dict(params)}
            for subscriber in self._subscribers.get(channel, ()):
                subscriber.enqueue(message)

    # ─── subscriptions ───────────────────────────────────────────────────

    async def subscribe(self, subscriber: Subscriber, channel: str) -> dict[str, Any] | None:
        """Register a subscriber and capture its snapshot atomically.

        ``Snapshot.fromSeq`` carries the protocol's only formal ordering rule --
        subsequent actions have ``serverSeq > fromSeq`` -- and no in-tree client
        buffers pre-snapshot envelopes. So registration and capture must happen
        under the same lock, and the caller must write the subscribe response to
        the connection's queue before any action for this channel. Because
        fan-out is an enqueue on that same queue, ordering then follows.

        Returns ``None`` for a stateless or unknown channel.
        """
        async with self._lock:
            self._register(subscriber, channel)
            if channel not in self._states:
                return None
            self._clear_owed(subscriber.client_id, [channel])
            return {
                "resource": channel,
                "state": self._visible_state(subscriber, channel),
                "fromSeq": self._seq,
            }

    def _clear_owed(self, client_id: str, channels: Iterable[str]) -> None:
        """Forget that *client_id* is owed a snapshot. MUST be called with the lock held."""
        for uri in channels:
            owed = self._snapshot_owed.get(uri)
            if owed is None:
                continue
            owed.pop(client_id, None)
            if not owed:
                del self._snapshot_owed[uri]

    def _prune_owed(self) -> None:
        """Drop owed entries whose client left and did not return in time. Lock held."""
        now = self._clock()
        for uri in list(self._snapshot_owed):
            owed = self._snapshot_owed[uri]
            expired = [c for c, at in owed.items() if at is not None and at <= now]
            for client_id in expired:
                del owed[client_id]
            if not owed:
                del self._snapshot_owed[uri]

    def _register(self, subscriber: Subscriber, channel: str) -> None:
        """Add a subscriber. MUST be called with the lock held."""
        subscribers = self._subscribers.setdefault(channel, set())
        first = not subscribers
        subscribers.add(subscriber)
        if first:
            self._notify_observer(channel, observed=True)

    async def unsubscribe(self, subscriber: Subscriber, channel: str) -> None:
        async with self._lock:
            subscribers = self._subscribers.get(channel)
            if subscribers is None or subscriber not in subscribers:
                return
            subscribers.discard(subscriber)
            if not subscribers:
                # The key goes too. A channel's entry outlives its last
                # subscriber otherwise, and every URI a peer has ever named --
                # including ones this host never registered -- is a permanent
                # dict entry a peer chooses the size of.
                del self._subscribers[channel]
                self._notify_observer(channel, observed=False)

    async def prune_subscribers(self, allowed: Callable[[Subscriber, str], bool]) -> None:
        """Drop every subscription for which ``allowed(subscriber, channel)`` is false.

        How a revoked grant ends a stream that is already open. *allowed* runs
        under the lock, so it must be synchronous and cheap.
        """
        async with self._lock:
            for channel in list(self._subscribers):
                subscribers = self._subscribers[channel]
                for subscriber in [s for s in subscribers if not allowed(s, channel)]:
                    subscribers.discard(subscriber)
                if not subscribers:
                    del self._subscribers[channel]
                    self._notify_observer(channel, observed=False)

    async def unsubscribe_all(self, subscriber: Subscriber) -> None:
        async with self._lock:
            # Materialised first: emptied channels are deleted below, and
            # deleting from the dict being iterated raises.
            self._prune_owed()
            for channel in [uri for uri, subs in self._subscribers.items() if subscriber in subs]:
                subscribers = self._subscribers[channel]
                subscribers.discard(subscriber)
                owed = self._snapshot_owed.get(channel)
                if (
                    owed is not None
                    and subscriber.client_id in owed
                    and not any(s.client_id == subscriber.client_id for s in subscribers)
                ):
                    # Gone, and nobody else holds the id: start the clock.
                    owed[subscriber.client_id] = self._clock() + self._owed_ttl
                if not subscribers:
                    del self._subscribers[channel]
                    self._notify_observer(channel, observed=False)

    def _notify_observer(self, channel: str, *, observed: bool) -> None:
        """Fire a lifecycle edge. Never lets the observer break the sequencer.

        This runs inside the critical section, so an exception escaping here
        would leave the lock held and the host wedged -- and the observer is
        embedder code.
        """
        if self.observer is None:
            return
        try:
            if observed:
                self.observer.channel_observed(channel)
            else:
                self.observer.channel_unobserved(channel)
        except Exception:
            _log.exception("subscription observer failed on %s", channel)

    def subscriber_count(self, channel: str) -> int:
        """How many subscribers *channel* has right now."""
        return len(self._subscribers.get(channel, ()))

    def subscribers_of(self, channel: str) -> frozenset[Subscriber]:
        """Who is subscribed to *channel* right now."""
        return frozenset(self._subscribers.get(channel, ()))

    def subscriptions_of(self, subscriber: Subscriber) -> set[str]:
        return {uri for uri, subs in self._subscribers.items() if subscriber in subs}

    # ─── reconnect ───────────────────────────────────────────────────────

    async def replay(
        self,
        last_seen_server_seq: int,
        subscriptions: Iterable[str],
        *,
        subscriber: Subscriber | None = None,
    ) -> dict[str, Any]:
        """Answer ``reconnect``: replay the gap, or fall back to snapshots.

        The result discriminates on ``type``. ``missing`` lists subscriptions
        that cannot be resumed -- disposed sessions, or resources the client may
        no longer observe -- which clients drop from their local set.

        *subscriber*, when given, is registered here for the channels this
        answer resumes and **only** those. Two reasons it happens inside this
        critical section rather than in the caller:

        * A channel this reply calls ``missing`` must not be left registered.
          The host would be telling the client "drop this" while still
          delivering it -- and since the URI may be registered later by
          somebody else, the stale subscriber then receives a *different*
          client's traffic on a channel it was told did not exist.
        * Registering before the log is read closes the ordering hole between
          the two. Registering after loses any envelope published in between;
          registering in a separate critical section delivers it twice, once by
          fan-out and once in ``actions``. Here, an envelope is either below the
          cursor and in the reply, or above it and enqueued -- never both.
        """
        async with self._lock:
            # Order-preservingly de-duplicated. `subscriptions` comes straight
            # off the wire and the schema does not forbid repeats: N copies of
            # one URI otherwise returned N copies of every missed envelope,
            # each with the same `serverSeq`. A conformant mirror folds each
            # one, so a chat's text came back multiplied -- and a 50 KB request
            # answered with 62 MB.
            self._prune_owed()
            requested = list(dict.fromkeys(subscriptions))
            known = [uri for uri in requested if uri in self._states]
            missing = [uri for uri in requested if uri not in self._states]

            if subscriber is not None:
                for uri in known:
                    self._register(subscriber, uri)

            # A sequence number ahead of ours cannot have come from this
            # process. With an in-memory allocator `serverSeq` restarts at 0
            # when the host does, so a client remembering 38 against a counter
            # at 0 is from a previous epoch. Replaying "nothing since 38" would
            # tell it it is up to date while its state is stale and
            # unrecoverable, which is worse than any gap. Force snapshots.
            #
            # A durable allocator (`core/seq.py`) makes this case rare rather
            # than routine, which is the point of having one.
            from_previous_epoch = last_seen_server_seq > self._seq

            # Decided per channel: one chatty channel evicting its own history
            # must not deny replay to a quiet one the same client also watches.
            # But the answer is still all-or-nothing, because `reconnect` gets
            # one `type` for the whole request -- so a single unreplayable
            # channel means snapshots, and the budget's job is to make that
            # rare rather than to make it partial.
            client_id = subscriber.client_id if subscriber is not None else None
            owed = client_id is not None and any(
                client_id in self._snapshot_owed.get(uri, ()) for uri in known
            )
            can_replay = (
                not from_previous_epoch
                and all(last_seen_server_seq >= self._evicted_through.get(uri, 0) for uri in known)
                and not owed
            )

            if can_replay:
                actions = sorted(
                    (
                        envelope
                        for uri in known
                        for envelope in self._log.get(uri, ())
                        if envelope["serverSeq"] > last_seen_server_seq
                        and self._may_receive(subscriber, uri, envelope)
                    ),
                    key=lambda envelope: envelope["serverSeq"],
                )
                return {"type": "replay", "actions": actions, "missing": missing}

            # The gap exceeds the replay buffer: fresh snapshots instead. This
            # is explicitly allowed, and is also the honest answer after a host
            # restart, when the counter no longer relates to what the client saw.
            #
            # NO `missing` here. `ReconnectSnapshotResult` is `{type,
            # snapshots}` -- the field exists only on `ReconnectReplayResult`
            # -- and the reference client's snapshot branch reads nothing but
            # `snapshots`: it reseats each named subscription and treats
            # absence from the array as the drop signal
            # (`remoteAgentHostProtocolClient.ts:_applyReconnectResult`). An
            # earlier revision returned `missing` on both branches, reasoning
            # that a restart otherwise stranded lost channels; the shipping
            # client never read it on this branch, so the extra member bought
            # nothing and failed a strict schema check. If the field ever
            # belongs here, that is an upstream spec change, not a unilateral
            # one on this wire.
            if client_id is not None:
                self._clear_owed(client_id, known)
            return {
                "type": "snapshot",
                "snapshots": [
                    {
                        "resource": uri,
                        "state": self._visible_state(subscriber, uri),
                        "fromSeq": self._seq,
                    }
                    for uri in known
                ],
            }
