"""The `ahp-py/quota` requests: what is sent, and what a malformed answer does."""

from __future__ import annotations

from typing import Any

import pytest

from ahp_client import AhpClient
from ahp_client.client.errors import AhpClientError
from ahp_client.testing import echo_host

LIST, READ = "ahp-py/listQuotaSources", "ahp-py/readQuota"
SOURCES = {"sources": [{"id": "a", "label": "Plan"}], "incomplete": True}
QUOTA = {"source": "a", "snapshot": {"pools": []}, "receivedAt": "2026-01-01T00:00:00+00:00"}


async def _call(wire: str, answer: Any, method: str, *args: str) -> tuple[Any, list[Any]]:
    async with echo_host() as host:
        host.on(wire, lambda _params: answer)
        client = AhpClient(host.transport())
        await client.connect()
        try:
            await client.initialize(client_id="c")
            result = await getattr(client, method)(*args)
        finally:
            await client.shutdown()
        return result, [m["params"] for m in host.received if m.get("method") == wire]


async def test_the_requests_and_their_answers() -> None:
    assert await _call(LIST, SOURCES, "list_quota_sources") == (SOURCES, [{}])
    assert await _call(READ, QUOTA, "read_quota", "a") == (QUOTA, [{"source": "a"}])


async def test_a_malformed_answer_is_an_error() -> None:
    with pytest.raises(AhpClientError, match="Invalid quota source response"):
        await _call(LIST, [], "list_quota_sources")
    with pytest.raises(AhpClientError, match="Invalid quota response"):
        await _call(READ, "x", "read_quota", "a")
