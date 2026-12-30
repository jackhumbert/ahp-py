"""Account quota snapshots shared by the host and its clients.

Pools and meters follow ACP's unstable quota proposal. The request names a
host-local source rather than an agent session; a gateway can translate that
opaque name without making a standalone host aware of federation.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Final, NotRequired, TypedDict

from ahp_protocol.errors import invalid_params

QUOTA_CAPABILITY: Final = "ahp-py/quota"
QUOTA_LIST_METHOD: Final = "ahp-py/listQuotaSources"
QUOTA_READ_METHOD: Final = "ahp-py/readQuota"

#: A meter's `_meta` key: a short sentence on why it has the `status` it has.
STATUS_REASON_META_KEY: Final = "ahp-py/statusReason"

#: Far deeper than any real snapshot; bounds the recursion over untrusted `_meta`.
_MAX_DEPTH: Final = 32


class QuotaMeter(TypedDict):
    meterId: str
    label: NotRequired[str]
    usedPercent: NotRequired[float]
    used: NotRequired[float]
    limit: NotRequired[float]
    remaining: NotRequired[float]
    unit: NotRequired[str]
    window: NotRequired[str]
    resetsAt: NotRequired[str]
    status: NotRequired[str]


class QuotaPool(TypedDict):
    poolId: str
    meters: list[QuotaMeter]
    label: NotRequired[str]
    description: NotRequired[str]
    url: NotRequired[str]
    state: NotRequired[str]


class QuotaSnapshot(TypedDict):
    pools: list[QuotaPool]


def source_id(params: Mapping[str, Any]) -> str:
    """Validate a read request's opaque source identifier."""
    value = params.get("source")
    if not isinstance(value, str) or not value:
        raise invalid_params("source must be a non-empty string")
    return value


def _json_copy(value: Any, depth: int = 0) -> Any:
    """An independent copy of a JSON value, refusing anything JSON cannot carry.

    Written out because `ext` may not import `json` (the package's import contract).
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if depth < _MAX_DEPTH:
        if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
            return {key: _json_copy(item, depth + 1) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_copy(item, depth + 1) for item in value]
    raise ValueError("quota snapshot must contain only JSON values, not too deeply nested")


def parse_snapshot(value: Any) -> dict[str, Any]:
    """Validate an ACP-shaped snapshot without discarding extension fields."""
    if not isinstance(value, Mapping) or not isinstance(value.get("pools"), list):
        raise ValueError("quota snapshot must contain a pools array")
    pool_ids: set[str] = set()
    for pool in value["pools"]:
        if not isinstance(pool, Mapping):
            raise ValueError("quota pool must be an object")
        pool_id, meters = pool.get("poolId"), pool.get("meters")
        if not isinstance(pool_id, str) or not pool_id or pool_id in pool_ids:
            raise ValueError("quota pool must have a unique non-empty poolId")
        pool_ids.add(pool_id)
        if not isinstance(meters, list):
            raise ValueError("quota pool must contain a meters array")
        for name in ("label", "description", "url", "state"):
            if pool.get(name) is not None and not isinstance(pool[name], str):
                raise ValueError(f"quota pool {name} must be a string")
        meter_ids: set[str] = set()
        for meter in meters:
            if not isinstance(meter, Mapping):
                raise ValueError("quota meter must be an object")
            meter_id = meter.get("meterId")
            if not isinstance(meter_id, str) or not meter_id or meter_id in meter_ids:
                raise ValueError("quota meter must have a unique non-empty meterId")
            meter_ids.add(meter_id)
            for name in ("label", "unit", "window", "resetsAt", "status"):
                if meter.get(name) is not None and not isinstance(meter[name], str):
                    raise ValueError(f"quota meter {name} must be a string")
            for name in ("usedPercent", "used", "limit", "remaining"):
                number = meter.get(name)
                if number is not None and (
                    not isinstance(number, (int, float))
                    or isinstance(number, bool)
                    or not math.isfinite(number)
                ):
                    raise ValueError(f"quota meter {name} must be a finite number")
    result: dict[str, Any] = _json_copy(value)
    return result


def vscode_snapshots(snapshot: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Project representable meters to VS Code's narrower quota metadata.

    Unknown durations use their pool and meter identifiers instead of being
    guessed. Duplicate labels cannot overwrite another pool's measurement.
    """
    result: dict[str, dict[str, Any]] = {}
    pools = snapshot.get("pools")
    if not isinstance(pools, list):
        return result
    for pool in pools:
        if not isinstance(pool, Mapping):
            continue
        pool_id, meters = pool.get("poolId"), pool.get("meters")
        if not isinstance(pool_id, str) or not isinstance(meters, list):
            continue
        for meter in meters:
            if not isinstance(meter, Mapping):
                continue
            meter_id = meter.get("meterId")
            if not isinstance(meter_id, str):
                continue
            window = meter.get("window")
            if not isinstance(window, str):
                window = ""
            name = {"PT5H": "session", "P7D": "weekly"}.get(window, meter_id)
            key = name if name not in result else f"{pool_id}:{meter_id}"
            suffix = 2
            base = key
            while key in result:
                key = f"{base}:{suffix}"
                suffix += 1
            used_percent = meter.get("usedPercent")
            projected: dict[str, Any] = {}
            if (
                isinstance(used_percent, (int, float))
                and not isinstance(used_percent, bool)
                and math.isfinite(used_percent)
            ):
                projected["remainingPercentage"] = max(0.0, min(100.0, 100.0 - used_percent))
            if meter.get("unit") == "requests":
                for source, target in (("used", "usedRequests"), ("limit", "entitlementRequests")):
                    value = meter.get(source)
                    if (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                    ):
                        projected[target] = value
            reset = meter.get("resetsAt")
            if isinstance(reset, str):
                projected["resetDate"] = reset
            if projected:
                result[key] = projected
    return result
