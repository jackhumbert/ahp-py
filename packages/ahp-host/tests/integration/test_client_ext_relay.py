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
    ) -> None:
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
            await self.client.request("createSession", {"channel": URI, "provider": "relay"})
        if subscribe:
            reply = await self.client.request("subscribe", {"channel": URI})
            assert "error" not in reply, reply
        self._pump = asyncio.create_task(self._answer_requests())
        return self

    async def _answer_requests(self) -> None:
        while (message := await self.client.transport.receive()) is not None:
            if "method" in message and "id" in message:
                self.received.append(dict(message))
                await self.client.transport.send(
                    {"jsonrpc": "2.0", "id": message["id"], **self.answer(message)}
                )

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


async def test_a_view_grantee_is_never_asked() -> None:
    policy = OwnedSessionPolicy(principal_from_header("x-user"))
    provider = PublisherProvider()
    host = Host(provider, policy)
    owner = Peer(host, "c1", None, user="alice")
    viewer = Peer(host, "c2", ["_acme/"], user="bob")
    try:
        await owner.connect(create=True)
        policy.grant(URI, Grantee("principal", "bob"), "view")
        await viewer.connect()
        with pytest.raises(NoRelayClientError):
            await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert viewer.received == []
        policy.grant(URI, Grantee("principal", "bob"), "drive")
        await provider.publishers[URI].relay_to_client("_acme/ask", {})
        assert len(viewer.received) == 1
    finally:
        await owner.close()
        await viewer.close()
        await host.aclose()
