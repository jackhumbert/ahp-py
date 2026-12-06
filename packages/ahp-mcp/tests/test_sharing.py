"""The sharing tools: against a host that supports sharing, and against stock ones."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ahp_client import connect
from ahp_host import Host
from ahp_host.core.policies import OwnedSessionPolicy
from ahp_host.provider.echo import EchoProvider
from ahp_protocol import Transport, memory_pair

from ahp_mcp import Fleet
from tests.support import World, mcp_client
from tests.test_tools import call, refused


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    built = World(tmp_path)
    yield built
    await built.aclose()


@pytest.fixture
async def sharing_host() -> AsyncIterator[Any]:
    host = Host(EchoProvider(provider_id="claude"), OwnedSessionPolicy(lambda info: "alice"))
    tasks: list[asyncio.Task[None]] = []

    async def dial() -> Transport:
        client_end, host_end = memory_pair()
        tasks.append(asyncio.create_task(host.serve(host_end)))
        return client_end

    yield lambda: connect(transport_factory=dial, client_id="ahp-mcp-test", reconnect=False)
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(BaseException):
            await task
    await host.aclose()


async def test_share_list_and_unshare(sharing_host: Any) -> None:
    async with mcp_client(Fleet(sharing_host)) as mcp:
        started = await call(mcp, "start_session", host="host", prompt="hi", folder="/")
        session = started["session"]
        assert (await call(mcp, "session_access", session=session))["grants"] == []
        assert "Shared" in await call(
            mcp, "share_session", session=session, grantee="user:bob", level="view"
        )
        await call(mcp, "share_session", session=session, grantee="group:dev", level="drive")
        grants = (await call(mcp, "session_access", session=session))["grants"]
        assert {"grantee": "user:bob", "level": "view"} in grants
        assert {"grantee": "group:dev", "level": "drive"} in grants
        assert "no longer" in await call(
            mcp, "unshare_session", session=session, grantee="user:bob"
        )
        grants = (await call(mcp, "session_access", session=session))["grants"]
        assert grants == [{"grantee": "group:dev", "level": "drive"}]


async def test_bad_grantees_and_levels_are_refused(sharing_host: Any) -> None:
    async with mcp_client(Fleet(sharing_host)) as mcp:
        session = "claude:/x"
        for bad in ("bob", "team:bob", "user:", ":bob", " "):
            for tool, extra in (("share_session", {"level": "view"}), ("unshare_session", {})):
                message = await refused(mcp, tool, session=session, grantee=bad, **extra)
                assert "grantee" in message, (tool, bad)
        message = await refused(
            mcp, "share_session", session=session, grantee="user:bob", level="admin"
        )
        assert "level must be one of view, drive" in message


async def test_a_host_without_sharing_says_so(world: World) -> None:
    async with mcp_client(Fleet(lambda: world.connect_host("node-a"))) as mcp:
        calls: list[tuple[str, dict[str, Any]]] = [
            ("share_session", {"grantee": "user:bob", "level": "view"}),
            ("unshare_session", {"grantee": "user:bob"}),
            ("session_access", {}),
        ]
        for tool, extra in calls:
            message = await refused(mcp, tool, session="claude:/x", **extra)
            assert "does not support sharing" in message, tool
