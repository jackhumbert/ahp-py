"""Passive account limits observed in local Claude SDK rate-limit events."""

from __future__ import annotations

import copy
import logging
import math
from datetime import UTC, datetime
from typing import Any

from ahp_protocol.ext.quota import STATUS_REASON_META_KEY
from claude_agent_sdk import RateLimitInfo

_WINDOWS = {
    "five_hour": "PT5H",
    "seven_day": "P7D",
    "seven_day_opus": "P7D",
    "seven_day_sonnet": "P7D",
}
_STATUSES = {"allowed": "ok", "allowed_warning": "warning", "rejected": "exceeded"}
#: Why extra usage was refused, where that is not a limit reached: it is off, not
#: in the plan, or unknown. Claude Code reports all of them as `rejected`. Its
#: other reasons (out of credits, a spend cap hit) are limits, and so is none.
_UNAVAILABLE = {
    "overage_not_provisioned": "Not turned on for this account",
    "no_limits_configured": "Not turned on for this account",
    "org_level_disabled": "Turned off by the organization",
    "org_service_level_disabled": "Turned off by the organization",
    "member_level_disabled": "Turned off for this account by its admin",
    "member_zero_credit_limit": "Turned off for this account by its admin",
    "group_zero_credit_limit": "Turned off for this group by its admin",
    "seat_tier_level_disabled": "Not included in this plan",
    "seat_tier_zero_credit_limit": "Not included in this plan",
    "fetch_error": "Claude could not check it",
    "unknown": "Claude did not say why",
}
_log = logging.getLogger(__name__)


def _explain_overage(meter: dict[str, Any], info: RateLimitInfo) -> None:
    """Call refused extra usage unavailable, and say why, unless a limit was reached."""
    reason = info.overage_disabled_reason
    if meter.get("status") == "exceeded" and isinstance(reason, str) and reason in _UNAVAILABLE:
        meter["status"] = "unavailable"
        meter["_meta"][STATUS_REASON_META_KEY] = _UNAVAILABLE[reason]


class ClaudeQuotaSource:
    def __init__(self) -> None:
        self._meters: dict[str, dict[str, Any]] = {}

    def observe(self, info: RateLimitInfo) -> None:
        kind = info.rate_limit_type
        if not isinstance(kind, str) or not kind:
            if info.overage_status is not None:
                self._observe_overage(info)
            return
        observed = datetime.now(UTC)
        meter: dict[str, Any] = {
            "meterId": kind,
            "label": kind.replace("_", " "),
            "_meta": {"ahp-py/observedAt": observed.isoformat()},
        }
        if kind in _WINDOWS:
            meter["window"] = _WINDOWS[kind]
        if isinstance(info.status, str) and info.status in _STATUSES:
            meter["status"] = _STATUSES[info.status]
        if kind == "overage":
            _explain_overage(meter, info)
        fraction = info.utilization
        if (
            isinstance(fraction, (int, float))
            and not isinstance(fraction, bool)
            and math.isfinite(fraction)
            and fraction >= 0
        ):
            meter["usedPercent"] = fraction * 100
        if info.resets_at is not None:
            try:
                meter["resetsAt"] = datetime.fromtimestamp(info.resets_at, UTC).isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                _log.warning("ignoring invalid Claude quota reset timestamp")
        self._meters[kind] = meter
        if kind != "overage" and info.overage_status is not None:
            self._observe_overage(info)

    def _observe_overage(self, info: RateLimitInfo) -> None:
        meter: dict[str, Any] = {
            "meterId": "overage",
            "label": "overage",
            "_meta": {"ahp-py/observedAt": datetime.now(UTC).isoformat()},
        }
        if isinstance(info.overage_status, str) and info.overage_status in _STATUSES:
            meter["status"] = _STATUSES[info.overage_status]
        _explain_overage(meter, info)
        if info.overage_resets_at is not None:
            try:
                meter["resetsAt"] = datetime.fromtimestamp(info.overage_resets_at, UTC).isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                _log.warning("ignoring invalid Claude overage reset timestamp")
        self._meters["overage"] = meter

    async def read_quota(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        meters = [
            meter
            for meter in self._meters.values()
            if "resetsAt" not in meter or datetime.fromisoformat(meter["resetsAt"]) > now
        ]
        if not meters:
            raise RuntimeError("no Claude rate-limit event has been observed")
        plan = [meter for meter in meters if meter["meterId"] != "overage"]
        overage = [meter for meter in meters if meter["meterId"] == "overage"]
        pools: list[dict[str, Any]] = []
        if plan:
            pools.append({"poolId": "plan", "label": "Claude plan", "meters": copy.deepcopy(plan)})
        if overage:
            pools.append(
                {"poolId": "overage", "label": "Extra usage", "meters": copy.deepcopy(overage)}
            )
        return {"pools": pools}
