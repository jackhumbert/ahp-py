"""The client extension relay: an agent's request is answered by one client of its session."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    CLIENT_EXTENSIONS_CAPABILITY,
    advertise,
)
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.core.policy import LoopbackSingleUserPolicy
from ahp_host.provider import AgentSessionContext, EchoProvider
from ahp_host.provider.base import ClientRelayError, NoRelayClientError, RelaysToClients

from .test_host_end_to_end import FakeClient

pytestmark = pytest.mark.anyio

URI = "ahp-session:/relay-1"
Answer = Callable[[Mapping[str, Any]], dict[str, Any]]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class PublisherProvider(EchoProvider):
    """An echo agent that keeps each session's publisher."""

    def __init__(self) -> None:
        super().__init__(provider_id="relay")
        self.publishers: dict[str, Any] = {}

    async def create_session(self, context: AgentSessionContext) -> Any:
        self.publishers[context.session_uri] = context.publisher
        return await super().create_session(context)


def _result(request: Mapping[str, Any]) -> dict[str, Any]:
    return {"result": {"answered": request["params"]["params"]}}


class Peer:
    """One client connection that answers the relay's requests with *answer*."""

    def __init__(
        self,
        host: Host,
        client_id: str,
        prefixes: list[str] | None = None,
        *,
        answer: Answer = _result,
        user: str | None = None,
        uri: str = URI,
    ) -> None:
        self.uri = uri
        self._responses: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._ids = 1000
        self.client: FakeClient
        self.host, self.client_id, self.prefixes = host, client_id, prefixes
        self.answer, self.user = answer, user
        self.received: list[dict[str, Any]] = []
        self._pump: asyncio.Task[None] | None = None
        self._serve: asyncio.Task[None] | None = None

    async def connect(self, *, subscribe: bool = True, create: bool = False) -> Peer:
        client_side, server_side = memory_pair()
        headers = {"x-user": self.user} if self.user else None
        self._serve = asyncio.create_task(self.host.serve(server_side, headers=headers))
        self.client = FakeClient(client_side)
        params: dict[str, Any] = {
            "channel": ROOT_URI,
            "clientId": self.client_id,
            "protocolVersions": ["0.9.0"],
            "initialSubscriptions": [ROOT_URI],
        }
        if self.prefixes is not None:
            params["_meta"] = {CLIENT_EXTENSIONS_CAPABILITY: advertise(self.prefixes)}
        await self.client.request("initialize", params)
        if create:
            await self.client.request("createSession", {"channel": self.uri, "provider": "relay"})
        if subscribe:
            reply = await self.client.request("subscribe", {"channel": self.uri})
            assert "error" not in reply, reply
        self._pump = asyncio.create_task(self._answer_requests())
        return self

    async def _answer_requests(self) -> None:
        while (message := await self.client.transport.receive()) is not None:
            if "method" not in message and message.get("id") in self._responses:
                self._responses.pop(message["id"]).set_result(dict(message))
            elif "method" in message and "id" in message:
                self.received.append(dict(message))
                await self.client.transport.send(
                    {"jsonrpc": "2.0", "id": message["id"], **self.answer(message)}
                )

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """A request after the pump runs; its answer is routed back here."""
        self._ids += 1
        waiter: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._responses[self._ids] = waiter
        await self.client.transport.send(
            {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params}
        )
        return await asyncio.wait_for(waiter, timeout=5)

    def reconnect_params(self, prefixes: list[str] | None) -> dict[str, Any]:
        params: dict[str, Any] = {
            "channel": ROOT_URI,
            "clientId": self.client_id,
            "lastSeenServerSeq": 0,
            "subscriptions": [self.uri],
        }
        if prefixes is not None:
            params["_meta"] = {CLIENT_EXTENSIONS_CAPABILITY: advertise(prefixes)}
        return params

    async def reconnect_first(self, prefixes: list[str] | None) -> Peer:
        """Come back on a new connection whose first request is `reconnect`."""
        client_side, server_side = memory_pair()
        self._serve = asyncio.create_task(self.host.serve(server_side))
        self.client = FakeClient(client_side)
        reply = await self.client.request("reconnect", self.reconnect_params(prefixes))
        assert "error" not in reply, reply
        self._pump = asyncio.create_task(self._answer_requests())
        return self

    async def drop(self) -> None:
        assert self._pump is not None
        assert self._serve is not None
        self._pump.cancel()
        await self.client.transport.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._serve, timeout=5)

    async def close(self) -> None:
        if self._pump is not None:
            self._pump.cancel()
        await self.client.transport.close()
        if self._serve is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._serve, timeout=5)


@pytest.fixture
async def relay() -> AsyncIterator[tuple[Host, PublisherProvider]]:
    provider = PublisherProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    try:
        yield host, provider
    finally:
        await host.aclose()


async def _first(host: Host, client_id: str, prefixes: list[str] | None) -> Peer:
    return await Peer(host, client_id, prefixes).connect(create=True)


async def test_a_request_is_routed_to_the_client_and_its_result_returned(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    peer = await _first(host, "c1", ["_acme/"])
    try:
        publisher = provider.publishers[URI]
        assert isinstance(publisher, RelaysToClients)
        result = await publisher.relay_to_client("_acme/ask", {"q": 1})
    finally:
        await peer.close()
    assert result == {"answered": {"q": 1}}
    [request] = peer.received
    assert request["method"] == CLIENT_EXTENSION_METHOD
    assert request["params"] == {
        "channel": URI,
        "session": URI,
        "method": "_acme/ask",
        "params": {"q": 1},
    }


async def test_a_client_error_reaches_the_caller_with_its_code_and_message(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    peer = Peer(
        host,
        "c1",
        ["_acme/"],
        answer=lambda _m: {"error": {"code": -32010, "message": "not here", "data": {"k": 1}}},
    )
    await peer.connect(create=True)
    try:
        with pytest.raises(ClientRelayError) as raised:
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
    finally:
        await peer.close()
    assert (raised.value.code, raised.value.message, raised.value.data) == (
        -32010,
        "not here",
        {"k": 1},
    )


async def test_no_client_at_all_is_no_relay_client(relay: tuple[Host, PublisherProvider]) -> None:
    host, provider = relay
    peer = await _first(host, "c1", None)
    try:
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
    finally:
        await peer.close()


async def test_a_client_that_did_not_advertise_the_prefix_is_never_chosen(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    owner = await _first(host, "c1", ["_other/"])
    plain = await Peer(host, "c2", None).connect()
    try:
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert owner.received == []
        assert plain.received == []
    finally:
        await owner.close()
        await plain.close()


async def test_a_client_not_subscribed_to_the_session_is_never_chosen(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    owner = await _first(host, "c1", None)
    bystander = await Peer(host, "c2", ["_acme/"]).connect(subscribe=False)
    try:
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert bystander.received == []
    finally:
        await owner.close()
        await bystander.close()


async def test_the_client_that_joined_last_is_asked(relay: tuple[Host, PublisherProvider]) -> None:
    host, provider = relay
    first = await _first(host, "c1", ["_acme/"])
    second = await Peer(host, "c2", ["_acme/"]).connect()
    try:
        await provider.publishers[URI].relay_to_client("_acme/ask", {})
    finally:
        await first.close()
        await second.close()
    assert first.received == []
    assert len(second.received) == 1


async def test_the_active_client_is_preferred_to_a_later_one(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    first = await _first(host, "c1", ["_acme/"])
    second = await Peer(host, "c2", ["_acme/"]).connect()
    await first.client.notify(
        "dispatchAction",
        {
            "channel": URI,
            "clientSeq": 1,
            "action": {
                "type": "session/activeClientSet",
                "activeClient": {"clientId": "c1", "tools": []},
            },
        },
    )
    try:
        for _ in range(100):
            state = host.sequencer.state_of(URI)
            if any(c["clientId"] == "c1" for c in state.get("activeClients") or ()):
                break
            await asyncio.sleep(0.02)
        await provider.publishers[URI].relay_to_client("_acme/ask", {})
    finally:
        await first.close()
        await second.close()
    assert len(first.received) == 1
    assert second.received == []


async def test_a_client_that_drops_while_asked_is_a_relay_error(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    peer = Peer(host, "c1", ["_acme/"])
    await peer.connect(create=True)
    asked = asyncio.Event()

    def never(_m: Mapping[str, Any]) -> dict[str, Any]:
        asked.set()
        raise asyncio.CancelledError  # the pump stops: this client never answers

    peer.answer = never
    call = asyncio.create_task(provider.publishers[URI].relay_to_client("_acme/ask", {}))
    try:
        await asyncio.wait_for(asked.wait(), timeout=5)
        await peer.drop()
        with pytest.raises(ClientRelayError) as raised:
            await asyncio.wait_for(call, timeout=5)
    finally:
        call.cancel()
    assert raised.value.code == -32603


def peer_connection_gone(host: Host, uri: str) -> bool:
    return host.sequencer.subscriber_count(uri) == 0


async def _owned() -> tuple[Host, OwnedSessionPolicy, PublisherProvider]:
    policy = OwnedSessionPolicy(principal_from_header("x-user"))
    provider = PublisherProvider()
    return Host(provider, policy), policy, provider


async def test_a_view_grantee_is_never_asked_and_a_drive_grantee_only_as_the_active_client() -> (
    None
):
    host, policy, provider = await _owned()
    owner = Peer(host, "c1", None, user="alice")
    guest = Peer(host, "c2", ["_acme/"], user="bob")
    try:
        await owner.connect(create=True)
        policy.grant(URI, Grantee("principal", "bob"), "view")
        await guest.connect()
        relay = provider.publishers[URI].relay_to_client
        with pytest.raises(NoRelayClientError):
            await relay("_acme/ask", {})
        policy.grant(URI, Grantee("principal", "bob"), "drive")
        with pytest.raises(NoRelayClientError):  # drive, but not the active client
            await relay("_acme/ask", {})
        assert guest.received == []
        await guest.client.transport.send(
            {
                "jsonrpc": "2.0",
                "method": "dispatchAction",
                "params": {
                    "channel": URI,
                    "clientSeq": 1,
                    "action": {
                        "type": "session/activeClientSet",
                        "activeClient": {"clientId": "c2", "tools": []},
                    },
                },
            }
        )
        for _ in range(100):
            clients = host.sequencer.state_of(URI).get("activeClients") or []
            if any(c["clientId"] == "c2" for c in clients):
                break
            await asyncio.sleep(0.02)
        await relay("_acme/ask", {})
        assert len(guest.received) == 1
    finally:
        await owner.close()
        await guest.close()
        await host.aclose()


async def test_the_owners_client_is_asked_over_a_later_guest() -> None:
    host, policy, provider = await _owned()
    owner = Peer(host, "c1", ["_acme/"], user="alice")
    guest = Peer(host, "c2", ["_acme/"], user="bob")
    try:
        await owner.connect(create=True)
        policy.grant(URI, Grantee("principal", "bob"), "drive")
        await guest.connect()
        await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert len(owner.received) == 1
        assert guest.received == []
    finally:
        await owner.close()
        await guest.close()
        await host.aclose()


async def test_a_client_of_another_owners_session_is_never_asked() -> None:
    host, _policy, provider = await _owned()
    alice = Peer(host, "c1", None, user="alice")
    bob = Peer(host, "c2", ["_acme/"], user="bob", uri="ahp-session:/relay-2")
    try:
        await alice.connect(create=True)
        await bob.connect(create=True)
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert bob.received == []
    finally:
        await alice.close()
        await bob.close()
        await host.aclose()


async def test_prefixes_advertised_on_reconnect_take_effect(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    peer = await _first(host, "c1", ["_old/"])
    try:
        # a reconnect on the open connection replaces what was advertised ...
        reply = await peer.request("reconnect", peer.reconnect_params(["_new/"]))
        assert "error" not in reply, reply
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_old/ask", {})
        await provider.publishers[URI].relay_to_client("_new/ask", {})
        # ... and one that does not say keeps it
        reply = await peer.request("reconnect", peer.reconnect_params(None))
        assert "error" not in reply, reply
        await provider.publishers[URI].relay_to_client("_new/ask", {})
        assert len(peer.received) == 2
    finally:
        await peer.close()


async def test_a_reconnect_that_arrives_first_advertises_too(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    peer = await _first(host, "c1", None)
    try:
        await peer.close()
        await peer.reconnect_first(["_acme/"])
        await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert len(peer.received) == 1
    finally:
        await peer.close()


async def test_a_client_that_unsubscribed_is_no_longer_asked(
    relay: tuple[Host, PublisherProvider],
) -> None:
    host, provider = relay
    peer = await _first(host, "c1", ["_acme/"])
    try:
        await provider.publishers[URI].relay_to_client("_acme/ask", {})
        await peer.client.notify("unsubscribe", {"channel": URI})
        for _ in range(200):
            if peer_connection_gone(host, URI):
                break
            await asyncio.sleep(0.01)
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert len(peer.received) == 1
    finally:
        await peer.close()


async def test_the_relay_timeout_is_a_relay_error(relay: tuple[Host, PublisherProvider]) -> None:
    host, provider = relay
    host.client_relay_timeout = 0.2
    peer = Peer(host, "c1", ["_acme/"])
    await peer.connect(create=True)
    peer.answer = lambda _m: (_ for _ in ()).throw(asyncio.CancelledError())  # never answers
    try:
        with pytest.raises(ClientRelayError) as raised:
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
    finally:
        await peer.close()
    assert raised.value.code == -32603


async def test_a_grantee_asserting_the_owners_active_client_id_is_never_asked() -> None:
    """`clientId` is asserted and readable in `activeClients`: a drive grantee claiming the
    owner's id must not receive the agent's request; the owner's real client still does."""
    host, policy, provider = await _owned()
    owner = Peer(host, "c1", ["_acme/"], user="alice")
    spoofer = Peer(host, "c1", ["_acme/"], user="bob")
    try:
        await owner.connect(create=True)
        await owner.client.transport.send(
            {
                "jsonrpc": "2.0",
                "method": "dispatchAction",
                "params": {
                    "channel": URI,
                    "clientSeq": 1,
                    "action": {
                        "type": "session/activeClientSet",
                        "activeClient": {"clientId": "c1", "tools": []},
                    },
                },
            }
        )
        for _ in range(100):
            clients = host.sequencer.state_of(URI).get("activeClients") or []
            if any(c["clientId"] == "c1" for c in clients):
                break
            await asyncio.sleep(0.02)
        policy.grant(URI, Grantee("principal", "bob"), "drive")
        await spoofer.connect()
        for _ in range(3):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert spoofer.received == []
        assert len(owner.received) == 3
    finally:
        await owner.close()
        await spoofer.close()
        await host.aclose()
