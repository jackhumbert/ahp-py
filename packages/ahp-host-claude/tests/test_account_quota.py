"""Rate limit events report account limits separately from turn usage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ahp_host.provider.base import AgentSessionContext, ChatContext
from ahp_protocol.ext.quota import STATUS_REASON_META_KEY
from claude_agent_sdk import RateLimitEvent, RateLimitInfo

from ahp_host_claude.agent import from_config, parse_agent_options
from ahp_host_claude.provider import ClaudeProvider
from ahp_host_claude.quota import ClaudeQuotaSource


async def test_events_from_local_chats_update_separate_windows(tmp_path: Path) -> None:
    provider = ClaudeProvider(tmp_path, quota_source=True)
    source = provider.quota_source
    assert source is not None
    with pytest.raises(RuntimeError, match="no Claude rate-limit"):
        await source.read_quota()
    reset = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    session = provider._new_local(
        AgentSessionContext(session_uri="s", chat_uri="c", provider_id="claude")
    )
    await session._on_message(
        RateLimitEvent(
            RateLimitInfo(
                status="allowed_warning",
                rate_limit_type="five_hour",
                resets_at=reset,
                utilization=0.8,
                overage_status="allowed",
            ),
            uuid="one",
            session_id="s",
        )
    )
    child = session._open_chat(ChatContext(session_uri="s", chat_uri="other"))
    await child._on_message(
        RateLimitEvent(
            RateLimitInfo(status="allowed", rate_limit_type="seven_day", utilization=0.25),
            uuid="two",
            session_id="s2",
        )
    )
    pools = (await source.read_quota())["pools"]
    assert [pool["poolId"] for pool in pools] == ["plan", "overage"]
    meters = pools[0]["meters"]
    assert [m["window"] for m in meters] == ["PT5H", "P7D"]
    assert [m["usedPercent"] for m in meters] == [80, 25]
    assert meters[0]["status"] == "warning"
    assert meters[0]["resetsAt"] == datetime.fromtimestamp(reset, UTC).isoformat()
    assert meters[0]["_meta"]["ahp-py/observedAt"]
    assert "resetsAt" not in meters[1]


@pytest.mark.parametrize(
    ("reason", "status", "why"),
    [
        ("overage_not_provisioned", "unavailable", "Not turned on for this account"),
        ("out_of_credits", "exceeded", None),
        ("org_spend_cap_reached", "exceeded", None),
        (None, "exceeded", None),
    ],
)
@pytest.mark.parametrize("kind", ["five_hour", "overage", None])
async def test_extra_usage_that_is_off_is_not_a_limit_reached(
    kind: Any, reason: str | None, status: str, why: str | None
) -> None:
    source = ClaudeQuotaSource()
    source.observe(
        RateLimitInfo(
            status="rejected" if kind == "overage" else "allowed",
            rate_limit_type=kind,
            overage_status="rejected",
            overage_disabled_reason=reason,
        )
    )
    meter = (await source.read_quota())["pools"][-1]["meters"][0]
    assert (meter["meterId"], meter["status"]) == ("overage", status)
    assert meter["_meta"].get(STATUS_REASON_META_KEY) == why


def test_quota_requires_opt_in(tmp_path: Path) -> None:
    assert parse_agent_options({}).quota_source is False
    assert from_config(roots=tmp_path, quota_source=True).quota_source is not None
    with pytest.raises(ValueError, match="quota_source must be true or false"):
        parse_agent_options({"quota_source": "yes"})
