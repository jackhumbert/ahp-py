"""ACP quota probing without creating a conversation."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import urllib.error
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from ahp_acp.errors import UnsupportedError

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AgentSpec
from ahp_host_acp.quota import (
    AgyQuotaSource,
    HttpQuotaSource,
    agy_snapshot,
    copilot_snapshot,
    ollama_snapshot,
)
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT


async def test_probe_before_session(tmp_path: Path) -> None:
    log = tmp_path / "methods.jsonl"
    provider = AcpProvider(
        tmp_path,
        AgentSpec(
            FAKE_AGENT,
            env={"FAKE_ACP_QUOTA": "1", "FAKE_ACP_LOG": str(log)},
            quota_source="acp",
        ),
    )
    assert provider.quota_source is provider
    result = await provider.read_quota()
    assert result["pools"][0]["meters"][0]["window"] == "P7D"
    methods = [json.loads(line)["method"] for line in log.read_text().splitlines()]
    assert methods == ["initialize", "quota/status"]


async def test_probe_checks_capability(tmp_path: Path) -> None:
    log = tmp_path / "methods.jsonl"
    provider = AcpProvider(
        tmp_path, AgentSpec(FAKE_AGENT, env={"FAKE_ACP_LOG": str(log)}, quota_source="acp")
    )
    with pytest.raises(UnsupportedError):
        await provider.read_quota()
    assert [json.loads(line)["method"] for line in log.read_text().splitlines()] == ["initialize"]


def test_source_config(tmp_path: Path) -> None:
    roots = Roots.single(tmp_path)
    provider = provider_from_options(
        {"command": list(FAKE_AGENT), "quota_source": "acp"}, roots, tmp_path
    )
    assert provider.quota_source is provider
    with pytest.raises(ConfigError):
        provider_from_options({"command": list(FAKE_AGENT), "quota_source": "bad"}, roots, tmp_path)


def test_ollama_balances_and_legacy_windows() -> None:
    current = ollama_snapshot(
        {
            "included": {
                "balance_usd": 72.5,
                "allowance_usd": 100,
                "period": {"until": "2026-10-15T09:30:00Z"},
            },
            "purchased": {"balance_usd": 25},
        }
    )
    included = current["pools"][0]["meters"][0]
    assert included["usedPercent"] == 27.5
    assert included["resetsAt"] == "2026-10-15T09:30:00Z"
    assert current["pools"][1]["meters"][0]["remaining"] == 25
    legacy = ollama_snapshot(
        {
            "included": {
                "session": {"remaining_percent": 75, "resets_at": "2026-10-01T07:00:00Z"},
                "weekly": {"remaining_percent": 40, "resets_at": "2026-10-05T00:00:00Z"},
            },
            "purchased": {"balance_usd": 0},
        }
    )
    first, weekly = legacy["pools"][0]["meters"]
    assert first["usedPercent"] == 25
    assert "window" not in first
    assert weekly["window"] == "P7D"
    assert weekly["usedPercent"] == 60


def test_agy_and_copilot_quotas() -> None:
    agy = agy_snapshot(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [
                                {
                                    "id": "weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.75,
                                    "reset_time": "2026-10-05T00:00:00Z",
                                }
                            ],
                        }
                    ]
                },
            },
        }
    )
    meter = agy["pools"][0]["meters"][0]
    assert meter["usedPercent"] == 25
    assert meter["window"] == "P7D"
    copilot = copilot_snapshot(
        {
            "quota_snapshots": {
                "premium_interactions": {
                    "entitlement": 300,
                    "remaining": 270,
                    "percent_remaining": 90,
                },
                "chat": {"unlimited": True, "remaining": 0, "entitlement": 0},
            },
            "quota_reset_date_utc": "2026-11-01T00:00:00Z",
        }
    )
    premium, unlimited = copilot["pools"][0]["meters"]
    assert premium["usedPercent"] == 10
    assert premium["limit"] == 300
    assert premium["resetsAt"] == "2026-11-01T00:00:00Z"
    assert unlimited["_meta"]["ahp-py/unlimited"] is True
    assert "usedPercent" not in unlimited


@pytest.mark.parametrize(
    ("convert", "value"),
    [(ollama_snapshot, {}), (agy_snapshot, {"status": "ERROR"}), (copilot_snapshot, {})],
)
def test_provider_errors_do_not_become_empty_snapshots(
    convert: Callable[[Any], dict[str, Any]], value: object
) -> None:
    with pytest.raises(ValueError, match=r"invalid|failed"):
        convert(value)


async def test_http_rate_limit_blocks_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    class Opener:
        def open(self, request: object, timeout: int) -> None:
            nonlocal calls
            calls += 1
            headers = Message()
            headers["Retry-After"] = "120"
            raise urllib.error.HTTPError("https://example.com", 429, "limited", headers, None)

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: Opener())
    source = HttpQuotaSource("ollama", {"OLLAMA_API_KEY": "test-key"})
    with pytest.raises(RuntimeError, match="HTTP 429"):
        await source.read_quota()
    with pytest.raises(RuntimeError, match="cooling down"):
        await source.read_quota()
    assert calls == 1


async def test_successful_reads_leave_no_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's cache expires early at a reset, so a second read may follow at once."""
    source = HttpQuotaSource("ollama", {"OLLAMA_API_KEY": "test-key"})
    monkeypatch.setattr(source, "_read", lambda: {"pools": []})
    assert await source.read_quota() == {"pools": []}
    assert await source.read_quota() == {"pools": []}


async def test_abandoned_read_does_not_fail_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = threading.Event(), threading.Event()
    calls = 0

    def read() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(5)
        return {"pools": []}

    source = HttpQuotaSource("ollama", {"OLLAMA_API_KEY": "test-key"})
    monkeypatch.setattr(source, "_read", read)
    abandoned = asyncio.create_task(source.read_quota())
    await asyncio.to_thread(started.wait, 5)
    abandoned.cancel()
    with pytest.raises(asyncio.CancelledError):
        await abandoned
    joined = asyncio.create_task(source.read_quota())
    await asyncio.sleep(0)
    release.set()
    assert await joined == {"pools": []}
    assert calls == 1  # it joined the request already in flight
    assert await source.read_quota() == {"pools": []}


async def test_any_failure_starts_a_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    def read() -> dict[str, Any]:
        raise OSError("unreachable")

    source = HttpQuotaSource("ollama", {"OLLAMA_API_KEY": "test-key"})
    monkeypatch.setattr(source, "_read", read)
    with pytest.raises(OSError, match="unreachable"):
        await source.read_quota()
    with pytest.raises(RuntimeError, match="cooling down"):
        await source.read_quota()


async def test_agy_command_result(tmp_path: Path) -> None:
    source = AgyQuotaSource(sys.executable, tmp_path, os.environ)
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {"groups": [{"name": "Gemini", "buckets": []}]},
        },
    }
    source.argv = [sys.executable, "-c", f"print({json.dumps(json.dumps(payload))})"]
    result = await source.read_quota()
    assert result["pools"][0]["label"] == "Gemini"
