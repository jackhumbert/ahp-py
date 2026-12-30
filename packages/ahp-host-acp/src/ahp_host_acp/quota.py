"""Opt-in account quota readers for ACP agents without quota/status."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypeGuard

from ahp_acp import kill_tree
from ahp_acp.connection import resolve_command


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def ollama_snapshot(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("included"), dict):
        raise ValueError("invalid Ollama balance")
    included = data["included"]
    meters: list[dict[str, Any]] = []
    if "balance_usd" in included or "allowance_usd" in included:
        balance, allowance = included.get("balance_usd"), included.get("allowance_usd")
        period = included.get("period")
        if not _number(balance) or not _number(allowance) or not isinstance(period, dict):
            raise ValueError("invalid Ollama included balance")
        reset = period.get("until")
        if not isinstance(reset, str):
            raise ValueError("invalid Ollama balance reset")
        meter: dict[str, Any] = {
            "meterId": "monthly",
            "label": "Included credits",
            "unit": "USD",
            "remaining": balance,
            "limit": allowance,
            "used": allowance - balance,
            "window": "P1M",
            "resetsAt": reset,
        }
        if allowance > 0:
            meter["usedPercent"] = 100 * (allowance - balance) / allowance
        meters.append(meter)
    else:
        for key in ("session", "weekly"):
            item = included.get(key)
            if (
                not isinstance(item, dict)
                or not _number(item.get("remaining_percent"))
                or not 0 <= item["remaining_percent"] <= 100
            ):
                raise ValueError("invalid Ollama legacy limit")
            reset = item.get("resets_at")
            if not isinstance(reset, str):
                raise ValueError("invalid Ollama legacy reset")
            meter = {
                "meterId": key,
                "label": key.capitalize(),
                "usedPercent": 100 - item["remaining_percent"],
                "resetsAt": reset,
            }
            if key == "weekly":
                meter["window"] = "P7D"
            meters.append(meter)
    pools: list[dict[str, Any]] = [{"poolId": "included", "label": "Included", "meters": meters}]
    purchased = data.get("purchased")
    if not isinstance(purchased, dict) or not _number(purchased.get("balance_usd")):
        raise ValueError("invalid Ollama purchased balance")
    pools.append(
        {
            "poolId": "purchased",
            "label": "Purchased credits",
            "meters": [
                {"meterId": "balance", "remaining": purchased["balance_usd"], "unit": "USD"}
            ],
        }
    )
    return {"pools": pools}


def copilot_snapshot(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("quota_snapshots"), dict):
        raise ValueError("invalid Copilot quota")
    reset = data.get("quota_reset_date_utc")
    if reset is not None and not isinstance(reset, str):
        raise ValueError("invalid Copilot reset")
    meters: list[dict[str, Any]] = []
    for key, item in data["quota_snapshots"].items():
        if not isinstance(key, str) or not key or not isinstance(item, dict):
            raise ValueError("invalid Copilot meter")
        meter: dict[str, Any] = {"meterId": key, "label": key.replace("_", " ")}
        if item.get("unlimited") is True:
            meter["_meta"] = {"ahp-py/unlimited": True}
        else:
            for name in ("remaining", "entitlement", "percent_remaining"):
                if name in item and not _number(item[name]):
                    raise ValueError("invalid Copilot quota amount")
            if "remaining" in item:
                meter["remaining"] = item["remaining"]
                meter["unit"] = "requests"
            if "entitlement" in item:
                meter["limit"] = item["entitlement"]
                meter["unit"] = "requests"
            if "percent_remaining" in item:
                meter["usedPercent"] = 100 - item["percent_remaining"]
        if reset:
            meter["resetsAt"] = reset
            meter["window"] = "P1M"
        meters.append(meter)
    return {"pools": [{"poolId": "copilot", "label": "Copilot", "meters": meters}]}


def agy_snapshot(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        raise ValueError("Antigravity usage command failed")
    command = data.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("invalid Antigravity usage response")
    body = command.get("data")
    if not isinstance(body, dict) or not isinstance(body.get("groups"), list):
        raise ValueError("invalid Antigravity usage groups")
    pools: list[dict[str, Any]] = []
    for group in body["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str):
            raise ValueError("invalid Antigravity usage group")
        if not isinstance(group.get("buckets"), list):
            raise ValueError("invalid Antigravity usage buckets")
        meters: list[dict[str, Any]] = []
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("id"), str):
                raise ValueError("invalid Antigravity usage bucket")
            fraction = bucket.get("remaining_fraction")
            if not _number(fraction) or not 0 <= fraction <= 1:
                raise ValueError("invalid Antigravity remaining fraction")
            meter: dict[str, Any] = {
                "meterId": bucket["id"],
                "usedPercent": (1 - fraction) * 100,
            }
            if isinstance(bucket.get("name"), str):
                meter["label"] = bucket["name"]
            if isinstance(bucket.get("reset_time"), str):
                meter["resetsAt"] = bucket["reset_time"]
            raw_window = bucket.get("window")
            window = (
                {"weekly": "P7D", "5h": "PT5H"}.get(raw_window)
                if isinstance(raw_window, str)
                else None
            )
            if window:
                meter["window"] = window
            meters.append(meter)
        pools.append({"poolId": group["name"], "label": group["name"], "meters": meters})
    return {"pools": pools}


class AgyQuotaSource:
    def __init__(self, executable: str, cwd: Path, env: Mapping[str, str]) -> None:
        self.argv = resolve_command([executable, "usage", "--json"])
        self.cwd = cwd
        self.env = env

    async def read_quota(self) -> dict[str, Any]:
        process = await asyncio.create_subprocess_exec(
            *self.argv,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=sys.platform != "win32",
        )
        finished = False
        try:
            async with asyncio.timeout(30):
                assert process.stdout is not None
                chunks: list[bytes] = []
                size = 0
                while chunk := await process.stdout.read(65536):
                    size += len(chunk)
                    if size > 1024 * 1024:
                        raise ValueError("Antigravity usage response is too large")
                    chunks.append(chunk)
                if await process.wait() != 0:
                    raise RuntimeError("Antigravity usage command failed")
                finished = True
                return agy_snapshot(json.loads(b"".join(chunks)))
        finally:
            if not finished:
                await kill_tree(process)
                await process.wait()


class HttpQuotaSource:
    """Fetch a provider's account endpoint without passing credentials to redirects.

    The host's cache spaces out successful reads. Only a failure starts a cooldown
    here: failures are not cached, so nothing else would keep a polling client from
    repeating them. A request outlives a caller that goes away, and the next caller
    joins it.
    """

    def __init__(self, kind: str, env: Mapping[str, str]) -> None:
        self.kind = kind
        self._token = env.get("OLLAMA_API_KEY" if kind == "ollama" else "GH_TOKEN")
        self._retry_after = 0.0
        self._pending: asyncio.Task[dict[str, Any]] | None = None

    async def read_quota(self) -> dict[str, Any]:
        if self._pending is not None and not self._pending.done():
            return await asyncio.shield(self._pending)
        if time.monotonic() < self._retry_after:
            raise RuntimeError("quota endpoint is cooling down")
        self._pending = asyncio.create_task(self._fetch())
        self._pending.add_done_callback(self._consume_exception)
        return await asyncio.shield(self._pending)

    @staticmethod
    def _consume_exception(task: asyncio.Task[dict[str, Any]]) -> None:
        if not task.cancelled():
            task.exception()

    async def _fetch(self) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(self._read)
        except Exception:
            # `_read` may already have set a longer one, from `Retry-After`.
            self._retry_after = max(self._retry_after, time.monotonic() + 60)
            raise

    def _read(self) -> dict[str, Any]:
        if self.kind == "ollama":
            url, variable, convert = (
                "https://ollama.com/api/balance",
                "OLLAMA_API_KEY",
                ollama_snapshot,
            )
        else:
            url, variable, convert = (
                "https://api.github.com/copilot_internal/user",
                "GH_TOKEN",
                copilot_snapshot,
            )
        token = self._token
        if not token:
            raise ValueError(f"{variable} is required")
        request = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}
        )
        try:
            with urllib.request.build_opener(_NoRedirect()).open(request, timeout=15) as response:
                body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise ValueError("quota response is too large")
            return convert(json.loads(body))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                value = exc.headers.get("Retry-After", "")
                seconds = int(value) if value.isascii() and value.isdigit() else 60
                self._retry_after = time.monotonic() + max(seconds, 60)
            raise RuntimeError(f"quota endpoint returned HTTP {exc.code}") from None
