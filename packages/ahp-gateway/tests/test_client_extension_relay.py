"""`ahp-py/clientExtension` through the gateway: only a surface that may answer is asked."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from ahp_client import AhpClient, RpcError, connect
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.provider import AgentSessionContext, EchoProvider
from ahp_host.provider.base import ClientRelayError, NoRelayClientError, RelaysToClients
from ahp_protocol import ROOT_URI
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    CLIENT_EXTENSIONS_CAPABILITY,
    advertise,
    request_params,
)

from ahp_gateway.registry import NodeRecord
from tests.fleet import DEV, Fleet, everyone_is_a_dev


class Capturing(EchoProvider):
    """An echo agent that keeps each session's publisher, so a test can play the agent."""

    def __init__(self, provider_id: str) -> None:
        super().__init__(provider_id=provider_id)
        self.publishers: dict[str, Any] = {}

    async def create_session(self, context: AgentSessionContext) -> Any:
        self.publishers[context.session_uri] = context.publisher
        return await super().create_session(context)


class Rig:
    def __init__(self) -> None:
        self.providers = {"node-a": Capturing("echo-one"), "node-b": Capturing("echo-two")}
        hosts = {n: Host(p, LoopbackSingleUserPolicy()) for n, p in self.providers.items()}
        records = [NodeRecord(n, f"mem://{n}", DEV) for n in hosts]
        self.fleet = Fleet(hosts, records, everyone_is_a_dev)

    def relay(self, session_uri: str, node: str = "node-a") -> Any:
        publisher = self.providers[node].publishers[session_uri]
        assert isinstance(publisher, RelaysToClients)
        return publisher.relay_to_client


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    built = Rig()
    yield built
    await built.fleet.aclose()


def _surface(rig: Rig, client_id: str, handlers: dict[str, Any] | None) -> Any:
    return connect(
        transport=rig.fleet.surface_transport(),
        reconnect=False,
        client_id=client_id,
        extensions=handlers,
    )


async def _acme(request: Any) -> Any:
    return {"answered": dict(request.params), "by": request.session}


async def test_a_relayed_request_is_answered_by_the_surface(rig: Rig) -> None:
    async with _surface(rig, "s1", {"_acme/": _acme}) as client:
        session = await client.create_session(provider="echo-one")
        got = await asyncio.wait_for(rig.relay(session.uri)("_acme/ask", {"q": 1}), 5)
    assert got == {"answered": {"q": 1}, "by": session.uri}


async def test_the_surfaces_error_reaches_the_node_with_its_code_and_message(rig: Rig) -> None:
    async def refuse(request: Any) -> Any:
        raise RpcError(-32010, "not here", {"k": 1})

    async with _surface(rig, "s1", {"_acme/": refuse}) as client:
        session = await client.create_session(provider="echo-one")
        with pytest.raises(ClientRelayError) as raised:
            await asyncio.wait_for(rig.relay(session.uri)("_acme/ask", {}), 5)
    assert raised.value.code == -32010
    assert raised.value.message == "not here"


async def test_a_prefix_the_surface_never_advertised_is_not_asked(rig: Rig) -> None:
    async with _surface(rig, "s1", {"_acme/": _acme}) as client:
        session = await client.create_session(provider="echo-one")
        with pytest.raises(NoRelayClientError):
            await rig.relay(session.uri)("_other/ask", {})


async def test_a_surface_without_extensions_is_never_asked(rig: Rig) -> None:
    async with _surface(rig, "s1", None) as client:
        session = await client.create_session(provider="echo-one")
        with pytest.raises(NoRelayClientError):
            await rig.relay(session.uri)("_acme/ask", {})


async def test_a_node_dropping_fails_the_request(rig: Rig) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(request: Any) -> Any:
        entered.set()
        await release.wait()
        return {}

    async with _surface(rig, "s1", {"_acme/": slow}) as client:
        session = await client.create_session(provider="echo-one")
        pending = asyncio.create_task(rig.relay(session.uri)("_acme/ask", {}))
        await asyncio.wait_for(entered.wait(), 5)
        await rig.fleet.connector.sever("node-a")
        with pytest.raises(ClientRelayError):
            await asyncio.wait_for(pending, 5)
        release.set()


async def test_a_surface_dropping_fails_the_request(rig: Rig) -> None:
    entered = asyncio.Event()

    async def slow(request: Any) -> Any:
        entered.set()
        await asyncio.Event().wait()

    async with _surface(rig, "s1", {"_acme/": slow}) as client:
        session = await client.create_session(provider="echo-one")
        pending = asyncio.create_task(rig.relay(session.uri)("_acme/ask", {}))
        await asyncio.wait_for(entered.wait(), 5)
        await rig.fleet.drop_surface()
        with pytest.raises(ClientRelayError):
            await asyncio.wait_for(pending, 5)


async def test_a_surface_that_is_not_subscribed_to_the_session_is_never_asked(rig: Rig) -> None:
    asked: list[str] = []

    async def bystander(request: Any) -> Any:
        asked.append("bystander")
        return {"by": "bystander"}

    async with (
        _surface(rig, "s1", {"_acme/": _acme}) as owner,
        _surface(rig, "s2", {"_acme/": bystander}) as other,
    ):
        session = await owner.create_session(provider="echo-one")
        await other.sessions()  # connected, with the prefix, and never opens the session
        got = await asyncio.wait_for(rig.relay(session.uri)("_acme/ask", {}), 5)
    assert got["by"] == session.uri
    assert asked == []


class _Spy:
    """The gateway's link to each node, so a test can play a node that asks anyway."""

    def __init__(self) -> None:
        self.links: dict[tuple[str, str], Any] = {}


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    from ahp_gateway.core import gateway as gateway_module
    from ahp_gateway.core.node import open_node_link as real

    found = _Spy()

    async def recording(node_id: str, *args: Any, **kwargs: Any) -> Any:
        link = await real(node_id, *args, **kwargs)
        found.links[(node_id, kwargs["client_id"])] = link
        return link

    monkeypatch.setattr(gateway_module, "open_node_link", recording)
    return found


async def test_a_node_cannot_ask_about_a_session_the_surface_does_not_hold(
    rig: Rig, spy: _Spy
) -> None:
    answered: list[str] = []

    async def handler(request: Any) -> Any:
        answered.append(request.session)
        return {}

    async with (
        _surface(rig, "s1", {"_acme/": handler}) as mine,
        _surface(rig, "s2", {"_acme/": handler}) as other,
    ):
        held = await mine.create_session(provider="echo-one")
        elsewhere = await other.create_session(provider="echo-one")
        link = spy.links[("node-a", "s1")]
        await link._answer(CLIENT_EXTENSION_METHOD, request_params(held.uri, "_acme/ask", {}))
        with pytest.raises(RpcError) as raised:
            await link._answer(
                CLIENT_EXTENSION_METHOD, request_params(elsewhere.uri, "_acme/ask", {})
            )
        assert raised.value.code == -32009
    assert answered == [held.uri]


async def test_a_node_cannot_ask_under_a_prefix_the_surface_did_not_advertise(
    rig: Rig, spy: _Spy
) -> None:
    async with _surface(rig, "s1", {"_acme/": _acme}) as client:
        session = await client.create_session(provider="echo-one")
        link = spy.links[("node-a", "s1")]
        with pytest.raises(RpcError) as raised:
            await link._answer(CLIENT_EXTENSION_METHOD, request_params(session.uri, "_x/ask", {}))
        assert raised.value.code == -32009


async def test_a_node_cannot_ask_about_another_nodes_session(rig: Rig, spy: _Spy) -> None:
    async with _surface(rig, "s1", {"_acme/": _acme}) as client:
        session = await client.create_session(provider="echo-two")  # lives on node-b
        link = spy.links[("node-a", "s1")]
        with pytest.raises(RpcError) as raised:
            await link._answer(
                CLIENT_EXTENSION_METHOD, request_params(session.uri, "_acme/ask", {})
            )
        assert raised.value.code == -32009


async def test_malformed_params_are_invalid_params(rig: Rig, spy: _Spy) -> None:
    async with _surface(rig, "s1", {"_acme/": _acme}) as client:
        await client.create_session(provider="echo-one")
        link = spy.links[("node-a", "s1")]
        with pytest.raises(RpcError) as raised:
            await link._answer(CLIENT_EXTENSION_METHOD, {"method": "_acme/ask"})
        assert raised.value.code == -32602


async def test_a_node_cannot_name_a_channel_other_than_the_session_it_was_checked_on(
    rig: Rig, spy: _Spy
) -> None:
    seen: list[str] = []

    async def handler(request: Any) -> Any:
        seen.append(request.session)
        return {}

    async with (
        _surface(rig, "s1", {"_acme/": handler}) as mine,
        _surface(rig, "s2", {"_acme/": handler}) as other,
    ):
        held = await mine.create_session(provider="echo-one")
        elsewhere = await other.create_session(provider="echo-one")
        link = spy.links[("node-a", "s1")]
        params = request_params(held.uri, "_acme/ask", {})
        params["channel"] = elsewhere.uri
        with pytest.raises(RpcError) as raised:
            await link._answer(CLIENT_EXTENSION_METHOD, params)
        assert raised.value.code == -32602
    assert seen == []


async def test_two_surfaces_on_one_node_are_asked_only_under_their_own_prefixes(
    rig: Rig,
) -> None:
    async def other(request: Any) -> Any:
        return {"by": "s2"}

    async with (
        _surface(rig, "s1", {"_acme/": _acme}) as first,
        _surface(rig, "s2", {"_other/": other}) as second,
    ):
        session = await first.create_session(provider="echo-one")
        await second.open_session(session.uri)
        got_acme = await asyncio.wait_for(rig.relay(session.uri)("_acme/ask", {"q": 1}), 5)
        got_other = await asyncio.wait_for(rig.relay(session.uri)("_other/ask", {}), 5)
        with pytest.raises(NoRelayClientError):
            await rig.relay(session.uri)("_third/ask", {})
    assert got_acme == {"answered": {"q": 1}, "by": session.uri}
    assert got_other == {"by": "s2"}


async def test_prefixes_advertised_on_reconnect_take_effect(rig: Rig) -> None:
    async with _surface(rig, "s0", {"_acme/": _acme}) as creator:
        session = await creator.create_session(provider="echo-one")

    raw = AhpClient(rig.fleet.surface_transport())

    async def answer(method: str, params: Any) -> Any:
        return {"method": method, "params": params["params"]}

    raw.set_server_request_handler(answer)
    await raw.connect()
    await raw.request(
        "reconnect",
        {
            "channel": ROOT_URI,
            "clientId": "s1",
            "lastSeenServerSeq": 0,
            "subscriptions": [ROOT_URI, session.uri],
            "_meta": {CLIENT_EXTENSIONS_CAPABILITY: advertise(["_new/"])},
        },
    )
    try:
        got = await asyncio.wait_for(rig.relay(session.uri)("_new/ask", {"n": 1}), 5)
        assert got == {"method": CLIENT_EXTENSION_METHOD, "params": {"n": 1}}
        with pytest.raises(NoRelayClientError):
            await rig.relay(session.uri)(
                "_acme/ask", {}
            )  # advertised before, not on this connection
    finally:
        await raw.shutdown()
