"""A request's `_meta` reaches the provider: `createSession`'s, and `subscribe`'s at resume."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.core.policy import Policy
from ahp_host.core.store import FileSessionStore
from ahp_host.provider import EchoProvider
from ahp_host.provider.base import AgentSessionContext
from ahp_host.provider.echo import EchoSession
from tests.unit.hosting import Wire, finished, state, turn_started

pytestmark = pytest.mark.anyio

URI = "echo:/meta-1"
_serving: list[asyncio.Task[None]] = []


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Recording(EchoProvider):
    """Keeps the `_meta` each create and resume was given."""

    def __init__(self) -> None:
        super().__init__()
        self.created: list[Any] = []
        self.resumed: list[Any] = []

    async def create_session(self, context: AgentSessionContext) -> EchoSession:
        self.created.append(context.meta)
        return await super().create_session(context)

    async def resume_session(self, context: AgentSessionContext) -> EchoSession:
        self.resumed.append(context.meta)
        return await super().resume_session(context)


def _host(tmp_path: Path, provider: Recording, policy: Policy | None = None) -> Host:
    return Host(
        provider,
        policy or LoopbackSingleUserPolicy(),
        store=FileSessionStore(tmp_path / "sessions", debounce=0.05),
        sequence_file=tmp_path / "seq",
    )


async def _wire(host: Host, client_id: str, user: str | None = None) -> Wire:
    client, server = memory_pair()
    headers = {"x-user": user} if user else None
    _serving.append(asyncio.create_task(host.serve(server, headers=headers)))
    wire = Wire(host, client)
    reply = await wire.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": client_id,
            "protocolVersions": ["1.0.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    assert "result" in reply, reply
    return wire


async def _create(wire: Wire, **params: Any) -> None:
    reply = await wire.request("createSession", {"channel": URI, "provider": "echo", **params})
    assert "error" not in reply, reply
    assert await wire.until(lambda: state(wire.host, URI).get("lifecycle") == "ready")


async def _turn(wire: Wire, chat: str, turn_id: str) -> None:
    await wire.dispatch(chat, turn_started(turn_id))
    assert await wire.until(lambda: finished(wire.host, chat, turn_id))


async def test_the_create_meta_reaches_the_provider(tmp_path: Path) -> None:
    provider = Recording()
    host = _host(tmp_path, provider)
    wire = await _wire(host, "c1")
    try:
        await _create(wire, _meta={"tenant": "acme"})
    finally:
        await wire.close()
        await host.aclose()
    assert provider.created == [{"tenant": "acme"}]


async def test_no_meta_is_none_and_a_provider_that_ignores_it_is_unaffected(
    tmp_path: Path,
) -> None:
    provider = Recording()
    host = _host(tmp_path, provider)
    wire = await _wire(host, "c1")
    try:
        await _create(wire)
        await wire.request("subscribe", {"channel": URI})
    finally:
        await wire.close()
        await host.aclose()
    assert provider.created == [None]


async def test_a_driving_subscribers_meta_reaches_the_resume(tmp_path: Path) -> None:
    first = Recording()
    host = _host(tmp_path, first)
    wire = await _wire(host, "c1")
    await _create(wire)
    await wire.close()
    await host.aclose()

    second = Recording()
    host = _host(tmp_path, second)
    assert await host.restore() == 1
    wire = await _wire(host, "c2")
    try:
        reply = await wire.request("subscribe", {"channel": URI, "_meta": {"tenant": "acme"}})
        assert "error" not in reply, reply
        chat = state(host, URI)["defaultChat"]
        await wire.request("subscribe", {"channel": chat})
        await _turn(wire, chat, "t1")
    finally:
        await wire.close()
        await host.aclose()
    assert second.resumed == [{"tenant": "acme"}]


async def test_a_viewers_subscribe_meta_never_reaches_the_resume(tmp_path: Path) -> None:
    def policy() -> OwnedSessionPolicy:
        return OwnedSessionPolicy(principal_from_header("x-user"))

    first = Recording()
    host = _host(tmp_path, first, policy())
    owner = await _wire(host, "c1", "alice")
    await _create(owner)
    await owner.close()
    await host.aclose()

    second = Recording()
    granted = policy()
    host = _host(tmp_path, second, granted)
    assert await host.restore() == 1
    granted.grant(URI, Grantee("principal", "bob"), "view")
    viewer = await _wire(host, "c2", "bob")
    owner = await _wire(host, "c3", "alice")
    try:
        reply = await viewer.request("subscribe", {"channel": URI, "_meta": {"tenant": "evil"}})
        assert "error" not in reply, reply
        reply = await owner.request("subscribe", {"channel": URI})
        chat = state(host, URI)["defaultChat"]
        await owner.request("subscribe", {"channel": chat})
        await _turn(owner, chat, "t1")
    finally:
        await viewer.close()
        await owner.close()
        await host.aclose()
    assert second.resumed == [None]
