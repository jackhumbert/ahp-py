"""Both edges over real sockets: surface -ws-> gateway -ws-> node."""

from __future__ import annotations

from ahp_client import connect
from ahp_host.ws.server import serve_websocket

from ahp_gateway.core import Gateway
from ahp_gateway.registry import NodeRecord, Principal, StaticInventory
from ahp_gateway.ws import (
    NodeCredentials,
    WebSocketNodeConnector,
    principal_headers,
    serve_gateway,
)
from tests.fleet import DEV, echo_host, everyone_is_a_dev


async def test_a_prompt_crosses_two_websocket_hops() -> None:
    node = echo_host("alpha")
    try:
        async with serve_websocket(node, connection_token="node-secret") as node_server:
            inventory = StaticInventory(
                [NodeRecord("node-a", f"ws://127.0.0.1:{node_server.bound_port}/", DEV)]
            )
            connector = WebSocketNodeConnector(
                lambda record, principal: NodeCredentials("node-secret")
            )
            gateway = Gateway(inventory, connector, everyone_is_a_dev)
            async with (
                serve_gateway(gateway, connection_token="surface-secret") as gateway_server,
                connect(
                    f"ws://127.0.0.1:{gateway_server.bound_port}/",
                    token="surface-secret",
                    reconnect=False,
                ) as client,
            ):
                assert [agent["provider"] for agent in client.agents()] == ["alpha"]
                session = await client.create_session(provider="alpha")
                result = await session.prompt("over the wire")
                assert "over the wire" in result.text
    finally:
        await node.aclose()


def _headers(principal: Principal, **kwargs: str) -> dict[str, str]:
    record = NodeRecord("node-a", "ws://127.0.0.1:1/", DEV)
    return dict(principal_headers("tok", **kwargs)(record, principal).headers)


def test_principal_headers_percent_encode_awkward_values() -> None:
    headers = _headers(Principal("a,b cé\r\nx", frozenset({"g,1", "team a", "über"})))
    assert headers["X-AHP-Principal"] == "a%2Cb%20c%C3%A9%0D%0Ax"
    assert headers["X-AHP-Groups"] == ",".join(sorted(["g%2C1", "team%20a", "%C3%BCber"]))
    for value in headers.values():
        assert not {"\r", "\n", " "} & set(value)


def test_principal_headers_omit_groups_when_there_are_none() -> None:
    assert _headers(Principal("alice", frozenset())) == {"X-AHP-Principal": "alice"}


def test_principal_headers_custom_names_and_token() -> None:
    record = NodeRecord("node-a", "ws://127.0.0.1:1/", DEV)
    source = principal_headers("tok", subject_header="X-Who", groups_header="X-Grp")
    creds = source(record, Principal("alice", frozenset({"eng"})))
    assert creds.token == "tok"
    assert dict(creds.headers) == {"X-Who": "alice", "X-Grp": "eng"}


def test_principal_headers_callable_token_sees_the_node() -> None:
    record = NodeRecord("node-a", "ws://127.0.0.1:1/", DEV)
    creds = principal_headers(lambda r: f"tok-{r.node_id}")(record, Principal("alice", frozenset()))
    assert creds.token == "tok-node-a"
