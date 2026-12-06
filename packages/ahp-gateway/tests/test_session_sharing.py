"""Session sharing through the gateway (`ahp-py/shareSession`, `ahp-py/sessionGrants`).

Both methods name the session in `channel`, so they route to its node with no special
case; the gateway stores nothing. The capability is advertised only when every node does.
"""

from __future__ import annotations

from typing import Any

import pytest
from ahp_client import AhpClient
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.core.policies import Grantee, OwnedSessionPolicy
from ahp_host.core.policy import Policy
from ahp_host.provider.echo import EchoProvider

from ahp_gateway.registry import NodeRecord
from tests.fleet import DEV, Fleet, everyone_is_a_dev

pytestmark = pytest.mark.anyio

WHO = {"kind": "principal", "id": "bob"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _node(provider: str, policy: Policy) -> Host:
    return Host(EchoProvider(provider_id=provider), policy)


def _owned() -> OwnedSessionPolicy:
    return OwnedSessionPolicy(lambda info: "alice")


def _fleet(a: Host, b: Host) -> Fleet:
    return Fleet(
        {"node-a": a, "node-b": b},
        [NodeRecord("node-a", "mem://a", DEV), NodeRecord("node-b", "mem://b", DEV)],
        everyone_is_a_dev,
    )


async def _handshake(fleet: Fleet) -> tuple[AhpClient, dict[str, Any]]:
    raw = AhpClient(fleet.surface_transport())
    await raw.connect()
    return raw, await raw.initialize(client_id="phone")


async def test_both_methods_reach_the_sessions_node_only() -> None:
    pa, pb = _owned(), _owned()
    fleet = _fleet(_node("alpha", pa), _node("beta", pb))
    try:
        raw, handshake = await _handshake(fleet)
        assert handshake["_meta"]["ahp-py/sessionSharing"] is True
        await raw.request("createSession", {"channel": "beta:/s", "provider": "beta"})
        await raw.request(
            "ahp-py/shareSession", {"channel": "beta:/s", "grantee": WHO, "level": "view"}
        )
        assert pb.grants_of("beta:/s") == {Grantee("principal", "bob"): "view"}
        listed = await raw.request("ahp-py/sessionGrants", {"channel": "beta:/s"})
        assert listed == {"grants": [{"grantee": WHO, "level": "view"}]}
        assert pa._grants == {}
        await raw.request(
            "ahp-py/shareSession", {"channel": "beta:/s", "grantee": WHO, "level": None}
        )
        assert pb.grants_of("beta:/s") == {}
        await raw.shutdown()
    finally:
        await fleet.aclose()


@pytest.mark.parametrize("a_shares", [True, False])
async def test_one_node_without_sharing_withholds_the_flag(a_shares: bool) -> None:
    def policy(shares: bool) -> Policy:
        return _owned() if shares else LoopbackSingleUserPolicy()

    fleet = _fleet(_node("alpha", policy(a_shares)), _node("beta", policy(not a_shares)))
    try:
        raw, handshake = await _handshake(fleet)
        assert "ahp-py/sessionSharing" not in handshake.get("_meta", {})
        await raw.shutdown()
    finally:
        await fleet.aclose()
