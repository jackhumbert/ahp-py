"""Provider-independent account quota sources."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol


class QuotaSource(Protocol):
    """A read-only source of one account's ACP-shaped quota snapshot."""

    async def read_quota(self) -> Mapping[str, Any]:
        """Read the latest snapshot available to the source."""
        ...
