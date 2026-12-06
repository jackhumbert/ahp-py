"""A real Host behind `gateway_principal`: identity only from a connection with the token."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import quote

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host
from ahp_host.core.policies import OwnedSessionPolicy, gateway_principal
from ahp_host.provider import EchoProvider

from .test_host_end_to_end import FakeClient

pytestmark = pytest.mark.anyio

TOKEN = "node-secret"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def shared() -> AsyncIterator[tuple[Host, OwnedSessionPolicy]]:
    gp = gateway_principal(TOKEN)
    policy = OwnedSessionPolicy(gp.principal_of, groups_of=gp.groups_of)
    host = Host(EchoProvider(), policy)
    try:
        yield host, policy
    finally:
        await host.aclose()


async def _connect(host: Host, headers: Mapping[str, str], token: str | None) -> FakeClient:
    client_transport, server_transport = memory_pair()
    serving = host.serve(server_transport, peer="gw", headers=headers, token=token)
    task = asyncio.create_task(serving)
    client = FakeClient(client_transport)
    client.serve_task = task  # type: ignore[attr-defined]
    return client


async def _initialize(client: FakeClient, client_id: str) -> dict[str, Any]:
    return await client.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": client_id,
            "protocolVersions": ["0.9.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )


async def test_each_subject_sees_only_its_own_sessions(
    shared: tuple[Host, OwnedSessionPolicy],
) -> None:
    host, _ = shared
    clients = {}
    for name in ("alice", "bob"):
        client = await _connect(host, {"x-ahp-principal": quote(name)}, TOKEN)
        assert "error" not in await _initialize(client, name)
        await client.request("createSession", {"channel": f"echo:/{name}", "provider": "echo"})
        await client.collect(seconds=0.3)
        clients[name] = client
    for name, client in clients.items():
        listing = (await client.request("listSessions", {"channel": ROOT_URI}))["result"]
        assert [i["resource"] for i in listing["items"]] == [f"echo:/{name}"]


async def test_right_headers_without_the_token_is_refused_at_initialize(
    shared: tuple[Host, OwnedSessionPolicy],
) -> None:
    host, _ = shared
    for token in (None, "wrong"):
        client = await _connect(host, {"x-ahp-principal": "alice"}, token)
        response = await _initialize(client, "mallory")
        assert response["error"]["code"] == -32009
