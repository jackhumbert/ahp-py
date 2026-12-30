"""Account quota remains connection-scoped across a gateway."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from ahp_client import AhpClient, RpcError
from ahp_host import ConnectionInfo, Host, LoopbackSingleUserPolicy
from ahp_host.provider.echo import EchoProvider

from ahp_gateway.registry import NodeRecord
from tests.fleet import DEV, Fleet, everyone_is_a_dev


class Source:
    def __init__(self, value: int) -> None:
        self.value = value
        self.calls = 0

    async def read_quota(self) -> dict[str, Any]:
        self.calls += 1
        await asyncio.sleep(0)
        return {
            "pools": [
                {"poolId": "plan", "meters": [{"meterId": "week", "usedPercent": self.value}]}
            ]
        }


class SelectivePolicy(LoopbackSingleUserPolicy):
    def may_read_quota(self, info: ConnectionInfo, source: str) -> bool:
        return info.client_id == "allowed"


class LegacyPolicy(LoopbackSingleUserPolicy):
    def __getattribute__(self, name: str) -> Any:
        if name == "may_read_quota":
            raise AttributeError(name)
        return super().__getattribute__(name)


class FailingPolicy(LoopbackSingleUserPolicy):
    def may_read_quota(self, info: ConnectionInfo, source: str) -> bool:
        raise RuntimeError("policy failure")


class RevocablePolicy(LoopbackSingleUserPolicy):
    allowed = True

    def may_read_quota(self, info: ConnectionInfo, source: str) -> bool:
        return self.allowed


async def test_gateway_routes_separate_accounts_and_enforces_policy() -> None:
    a, b = Source(25), Source(75)
    hosts = {
        "a": Host(EchoProvider(provider_id="a"), SelectivePolicy(), quota_sources={"same": a}),
        "b": Host(EchoProvider(provider_id="b"), SelectivePolicy(), quota_sources={"same": b}),
    }
    fleet = Fleet(
        hosts,
        [NodeRecord("a", "mem://a", DEV), NodeRecord("b", "mem://b", DEV)],
        everyone_is_a_dev,
    )
    one = AhpClient(fleet.surface_transport())
    two = AhpClient(fleet.surface_transport())
    denied = AhpClient(fleet.surface_transport())
    try:
        await asyncio.gather(one.connect(), two.connect(), denied.connect())
        first = await one.initialize(client_id="allowed")
        await two.initialize(client_id="allowed")
        blocked = await denied.initialize(client_id="denied")
        assert "ahp-py/quota" in first["_meta"]
        assert "ahp-py/quota" not in blocked.get("_meta", {})
        sources = (await one.list_quota_sources())["sources"]
        assert len(sources) == 2
        ids = [item["id"] for item in sources]
        assert [item["label"] for item in sources] == ["same", "same"]
        assert [item["_meta"]["ahp-gateway/node"] for item in sources] == ["a", "b"]
        assert len(set(ids)) == 2
        assert "same" not in ids
        results = await asyncio.gather(
            *(one.read_quota(source) for source in ids for _ in range(2))
        )
        assert {r["snapshot"]["pools"][0]["meters"][0]["usedPercent"] for r in results} == {25, 75}
        assert (a.calls, b.calls) == (1, 1)
        assert all(r["source"] in ids and r["receivedAt"] for r in results)
        with pytest.raises(RpcError):
            await two.read_quota(ids[0])
        with pytest.raises(RpcError):
            await denied.read_quota(ids[0])
        with pytest.raises(RpcError):
            await denied.list_quota_sources()
    finally:
        await asyncio.gather(one.shutdown(), two.shutdown(), denied.shutdown())
        await fleet.gateway.aclose()
        await fleet.aclose()


@pytest.mark.parametrize("policy", [LegacyPolicy(), FailingPolicy()])
async def test_missing_or_failing_policy_denies_quota(
    policy: LoopbackSingleUserPolicy,
) -> None:
    source = Source(30)
    host = Host(EchoProvider(provider_id="a"), policy, quota_sources={"a": source})
    fleet = Fleet({"a": host}, [NodeRecord("a", "mem://a", DEV)], everyone_is_a_dev)
    client = AhpClient(fleet.surface_transport())
    try:
        await client.connect()
        handshake = await client.initialize(client_id="allowed")
        assert "ahp-py/quota" not in handshake.get("_meta", {})
        with pytest.raises(RpcError):
            await client.read_quota("a")
        assert source.calls == 0
    finally:
        await client.shutdown()
        await fleet.gateway.aclose()
        await fleet.aclose()


async def test_node_rechecks_policy_after_discovery() -> None:
    source, policy = Source(30), RevocablePolicy()
    host = Host(EchoProvider(provider_id="a"), policy, quota_sources={"a": source})
    fleet = Fleet({"a": host}, [NodeRecord("a", "mem://a", DEV)], everyone_is_a_dev)
    client = AhpClient(fleet.surface_transport())
    try:
        await client.connect()
        await client.initialize(client_id="allowed")
        source_id = (await client.list_quota_sources())["sources"][0]["id"]
        policy.allowed = False
        with pytest.raises(RpcError):
            await client.read_quota(source_id)
        assert source.calls == 0
    finally:
        await client.shutdown()
        await fleet.gateway.aclose()
        await fleet.aclose()
