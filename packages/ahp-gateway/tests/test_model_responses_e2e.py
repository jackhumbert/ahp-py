"""`ext-model-responses` through the gateway: surface -ws-> gateway -ws-> node.

The gateway forwards `x-createModelResponse` and the `x-model-response:` channel like any
other command and channel; it claims the client-chosen channel for the node that took the
command so the pipelined `subscribe` routes there. Every surface dials its own link to
the node, so the node's "only the creating connection" rule keeps the channel private to
the surface that created it - proved here with a second surface.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from ahp_client import Client, connect
from ahp_client.client.errors import AhpClientError, RpcError
from ahp_host import ConnectionInfo, Host
from ahp_host.core.policies import OwnedSessionPolicy, gateway_principal
from ahp_host.provider.echo import EchoProvider
from ahp_host.ws.server import serve_websocket
from ahp_protocol.ext.model_responses import new_model_response_uri

from ahp_gateway.core import Gateway
from ahp_gateway.registry import NodeRecord, Principal, StaticInventory
from ahp_gateway.ws import WebSocketNodeConnector, principal_headers, serve_gateway
from tests.fleet import DEV

pytestmark = pytest.mark.anyio

NODE_TOKEN = "node-secret"
USERS = {
    "tok-alice": Principal("alice", DEV),
    "tok-bob": Principal("bob", DEV),
}
USER = {"role": "user", "parts": [{"kind": "text", "text": "hello gateway world"}]}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _authenticate(info: ConnectionInfo) -> Principal | None:
    return USERS.get(info.token or "")


class _Slow(EchoProvider):
    """Holds a model response open until `release` is set."""

    def __init__(self) -> None:
        super().__init__(provider_id="alpha")
        self.release = asyncio.Event()

    async def run_model_response(self, request: Any, sink: Any) -> None:
        await self.release.wait()
        await super().run_model_response(request, sink)


@asynccontextmanager
async def _stack(tmp_path: Path, provider: EchoProvider | None = None) -> AsyncIterator[str]:
    gp = gateway_principal(NODE_TOKEN)
    policy = OwnedSessionPolicy(principal_of=gp.principal_of, groups_of=gp.groups_of)
    host = Host(
        provider or EchoProvider(provider_id="alpha"), policy, sequence_file=tmp_path / "seq"
    )
    try:
        async with serve_websocket(host, connection_token=NODE_TOKEN) as node_server:
            inventory = StaticInventory(
                [NodeRecord("node-a", f"ws://127.0.0.1:{node_server.bound_port}/", DEV)]
            )
            connector = WebSocketNodeConnector(credentials=principal_headers(NODE_TOKEN))
            gateway = Gateway(inventory, connector, _authenticate)
            async with serve_gateway(gateway) as gateway_server:
                yield f"ws://127.0.0.1:{gateway_server.bound_port}/"
    finally:
        await host.aclose()


@asynccontextmanager
async def _as(url: str, who: str) -> AsyncIterator[Client]:
    async with connect(url, token=f"tok-{who}", reconnect=False, client_id=who) as client:
        yield client


async def test_a_model_response_streams_through_the_gateway(tmp_path: Path) -> None:
    async with _stack(tmp_path) as url, _as(url, "alice") as alice:
        response = await alice.create_model_response(
            provider="alpha", model="echo-1", messages=[USER]
        )
        states: list[dict[str, Any]] = [state async for state in response]
        final = await response.result()
        assert states[-1] == final
        assert final["lifecycle"]["status"] == "completed"
        assert final["parts"][0]["content"] == "hello gateway world"


async def test_the_channel_is_private_to_its_creating_surface(tmp_path: Path) -> None:
    slow = _Slow()
    async with _stack(tmp_path, slow) as url, _as(url, "alice") as alice, _as(url, "bob") as bob:
        uri = new_model_response_uri()
        first = await alice.create_model_response(
            provider="alpha", model="echo-1", messages=[USER], uri=uri
        )
        with pytest.raises(RpcError) as refused:
            await bob.protocol.subscribe(uri)
        assert refused.value.code == -32009
        # Nor can bob take the URI for a call of his own.
        with pytest.raises(AhpClientError):
            await bob.create_model_response(
                provider="alpha", model="echo-1", messages=[USER], uri=uri
            )
        # alice's response is untouched.
        slow.release.set()
        final = await asyncio.wait_for(first.result(), 5)
        assert final["lifecycle"]["status"] == "completed"
