"""Session sharing over real sockets: surface -ws-> gateway -ws-> one owned-policy node.

alice owns a session, bob is in group "team", carol is an outsider. All three are
admitted to the node. The node trusts the principal headers the gateway sends.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from ahp_client import Client, connect
from ahp_host import ConnectionInfo, Host
from ahp_host.core.policies import OwnedSessionPolicy, gateway_principal
from ahp_host.core.store import FileSessionStore
from ahp_host.provider.echo import EchoProvider
from ahp_host.ws.server import serve_websocket

from ahp_gateway.core import Gateway
from ahp_gateway.registry import NodeRecord, Principal, StaticInventory
from ahp_gateway.ws import WebSocketNodeConnector, principal_headers, serve_gateway
from tests.fleet import DEV

pytestmark = pytest.mark.anyio

NODE_TOKEN = "node-secret"
USERS = {
    "tok-alice": Principal("alice", DEV),
    "tok-bob": Principal("bob", DEV | {"team"}),
    "tok-carol": Principal("carol", DEV),
}
TEAM = {"kind": "group", "id": "team"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _node(tmp_path: Path) -> tuple[Host, OwnedSessionPolicy]:
    gp = gateway_principal(NODE_TOKEN)
    policy = OwnedSessionPolicy(principal_of=gp.principal_of, groups_of=gp.groups_of)
    host = Host(
        EchoProvider(provider_id="alpha"),
        policy,
        store=FileSessionStore(tmp_path / "sessions", debounce=0.05),
        sequence_file=tmp_path / "seq",
    )
    return host, policy


def _authenticate(info: ConnectionInfo) -> Principal | None:
    return USERS.get(info.token or "")


@asynccontextmanager
async def _stack(host: Host) -> AsyncIterator[str]:
    """Serve *host* and a gateway in front of it; yield the gateway's URL."""
    async with serve_websocket(host, connection_token=NODE_TOKEN) as node_server:
        inventory = StaticInventory(
            [NodeRecord("node-a", f"ws://127.0.0.1:{node_server.bound_port}/", DEV)]
        )
        connector = WebSocketNodeConnector(credentials=principal_headers(NODE_TOKEN))
        gateway = Gateway(inventory, connector, _authenticate)
        async with serve_gateway(gateway) as gateway_server:
            yield f"ws://127.0.0.1:{gateway_server.bound_port}/"


@asynccontextmanager
async def _as(url: str, who: str) -> AsyncIterator[Client]:
    async with connect(url, token=f"tok-{who}", reconnect=False, client_id=who) as client:
        yield client


async def _uris(client: Client) -> list[str]:
    listing = await client.sessions()
    return [item["resource"] for item in listing.get("items", [])]


async def _share(client: Client, uri: str, level: str | None) -> None:
    await client.protocol.request(
        "ahp-py/shareSession", {"channel": uri, "grantee": TEAM, "level": level}
    )


async def _settle() -> None:
    await asyncio.sleep(0.3)  # the store's debounce


async def _drives(client: Client, uri: str) -> bool:
    """Whether a prompt from *client* is accepted."""
    session = await client.open_session(uri)
    try:
        result: Any = await asyncio.wait_for(session.prompt("hello from a guest"), 5)
    except Exception:
        return False
    return "hello from a guest" in getattr(result, "text", "")


async def test_sharing_end_to_end(tmp_path: Path) -> None:
    host, _ = _node(tmp_path)
    try:
        async with _stack(host) as url, _as(url, "alice") as alice:
            session = await alice.create_session(provider="alpha")
            uri = session.uri
            await session.prompt("mine")
            await _settle()

            # 1. Nobody else sees it.
            async with _as(url, "bob") as bob, _as(url, "carol") as carol:
                assert uri in await _uris(alice)
                assert uri not in await _uris(bob)
                assert uri not in await _uris(carol)

            # 2. view for the team: bob reads, cannot drive; carol sees nothing.
            await _share(alice, uri, "view")
            async with _as(url, "bob") as bob, _as(url, "carol") as carol:
                assert uri in await _uris(bob)
                assert uri not in await _uris(carol)
                guest = await bob.open_session(uri)
                assert guest.state
                assert not await _drives(bob, uri)

            # 3. drive.
            await alice.protocol.request(
                "ahp-py/shareSession", {"channel": uri, "grantee": TEAM, "level": "drive"}
            )
            async with _as(url, "bob") as bob:
                assert await _drives(bob, uri)

            # 4. revoke.
            await _share(alice, uri, None)
            async with _as(url, "bob") as bob:
                assert uri not in await _uris(bob)
            await _share(alice, uri, "drive")
            await _settle()
    finally:
        await host.aclose()

    # 5. A restarted host still honours the grant.
    host2, policy2 = _node(tmp_path)
    try:
        assert await host2.restore() == 1
        async with _stack(host2) as url, _as(url, "bob") as bob, _as(url, "carol") as carol:
            (uri,) = await _uris(bob)
            assert await _uris(carol) == []
            assert list(policy2.grants_of(uri).values()) == ["drive"]
            assert await _drives(bob, uri)
    finally:
        await host2.aclose()
