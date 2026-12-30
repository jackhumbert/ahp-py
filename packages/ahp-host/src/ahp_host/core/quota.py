"""Per-source, bounded quota reads shared by connections to a host."""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ahp_protocol.errors import internal_error
from ahp_protocol.ext.quota import parse_snapshot

from ahp_host.provider.quota import QuotaSource

_log = logging.getLogger(__name__)


class Quotas:
    def __init__(self, sources: Mapping[str, QuotaSource], *, interval: float = 60) -> None:
        self.sources = dict(sources)
        self.interval = interval
        self._locks = {source: asyncio.Lock() for source in sources}
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    async def read(self, source: str) -> dict[str, Any]:
        async with self._locks[source]:
            now = asyncio.get_running_loop().time()
            cached = self._cache.get(source)
            if cached is not None and now < cached[0]:
                return copy.deepcopy(cached[1])
            try:
                snapshot = parse_snapshot(await self.sources[source].read_quota())
            except Exception as exc:
                _log.warning("quota source %s failed (%s)", source, type(exc).__name__)
                raise internal_error("Quota source could not be read") from exc
            result = {
                "source": source,
                "snapshot": snapshot,
                "receivedAt": datetime.now(UTC).isoformat(),
            }
            ttl = self.interval
            wall_time = datetime.now(UTC)
            for pool in snapshot["pools"]:
                for meter in pool["meters"]:
                    reset = meter.get("resetsAt")
                    if not isinstance(reset, str):
                        continue
                    try:
                        timestamp = datetime.fromisoformat(reset.replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if timestamp.tzinfo is not None:
                        ttl = min(ttl, max(0.0, (timestamp - wall_time).total_seconds()))
            self._cache[source] = (asyncio.get_running_loop().time() + ttl, copy.deepcopy(result))
            return result
