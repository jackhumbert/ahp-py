"""Quota reads cache successes and never cache failures."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from ahp_protocol.errors import AhpError

from ahp_host.core.quota import Quotas

pytestmark = pytest.mark.anyio


class Source:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def read_quota(self) -> dict[str, Any]:
        self.calls += 1
        await asyncio.sleep(0)
        if self.fail:
            raise ValueError("private provider details")
        return {"pools": [{"poolId": "p", "meters": [{"meterId": "m", "usedPercent": 30}]}]}


async def test_cache_is_shared_and_return_values_are_independent() -> None:
    source = Source()
    quotas = Quotas({"a": source})
    first, second = await asyncio.gather(quotas.read("a"), quotas.read("a"))
    assert source.calls == 1
    assert first["receivedAt"] == second["receivedAt"]
    first["snapshot"]["pools"].clear()
    assert (await quotas.read("a"))["snapshot"]["pools"]


async def test_failed_reads_are_sanitized_and_retried() -> None:
    source = Source()
    source.fail = True
    quotas = Quotas({"a": source})
    with pytest.raises(AhpError, match="Quota source could not be read") as caught:
        await quotas.read("a")
    assert "private provider details" not in str(caught.value)
    source.fail = False
    assert (await quotas.read("a"))["snapshot"]["pools"]
    assert source.calls == 2


async def test_expired_reset_is_not_cached() -> None:
    class Expired:
        def __init__(self) -> None:
            self.calls = 0

        async def read_quota(self) -> dict[str, Any]:
            self.calls += 1
            return {
                "pools": [
                    {
                        "poolId": "p",
                        "meters": [{"meterId": "m", "resetsAt": "2000-01-01T00:00:00Z"}],
                    }
                ]
            }

    source = Expired()
    quotas = Quotas({"a": source})
    await quotas.read("a")
    await quotas.read("a")
    assert source.calls == 2
