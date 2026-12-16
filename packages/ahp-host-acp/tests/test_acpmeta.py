"""`AgentSpec.forward_meta` and `meta_filter`: a client's `_meta` goes to the agent when asked."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from ahp_client import connect
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.provider.base import UserMessage
from ahp_protocol.transport import memory_pair

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingSink, context

SENT = {"tenant": "acme", "ahp-py/origin": {"x": 1}, "trace": {"id": "t-1"}}


def _log(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _requests(path: Path, method: str) -> list[dict[str, Any]]:
    return [e["params"] for e in _log(path) if e["method"] == method]


def _provider(tmp_path: Path, **spec: Any) -> AcpProvider:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    env = {"FAKE_ACP_LOG": str(tmp_path / "log"), "FAKE_ACP_STORE": str(tmp_path / "store")}
    return AcpProvider(ws, AgentSpec(FAKE_AGENT, env=env, **spec))


async def _turn(session: Any, text: str, meta: Mapping[str, Any] | None = None) -> None:
    raw = {"text": text, **({"_meta": dict(meta)} if meta is not None else {})}
    await session.send_user_message(UserMessage(text=text, raw=raw), RecordingSink())


async def test_create_and_prompt_meta_are_forwarded_when_on(tmp_path: Path) -> None:
    provider = _provider(tmp_path, forward_meta=True)
    session = await provider.create_session(context(tmp_path / "ws", meta=SENT))
    try:
        await _turn(session, "hello", SENT)
    finally:
        await session.aclose()
    log = tmp_path / "log"
    [new] = _requests(log, "session/new")
    assert new["_meta"] == {"tenant": "acme", "trace": {"id": "t-1"}}
    [prompt] = _requests(log, "session/prompt")
    assert prompt["_meta"] == {"tenant": "acme", "trace": {"id": "t-1"}}


async def test_nothing_is_forwarded_by_default(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    session = await provider.create_session(context(tmp_path / "ws", meta=SENT))
    try:
        await _turn(session, "hello", SENT)
    finally:
        await session.aclose()
    log = tmp_path / "log"
    assert all("_meta" not in p for p in _requests(log, "session/new"))
    assert all("_meta" not in p for p in _requests(log, "session/prompt"))


async def test_the_filter_sees_each_method_and_decides(tmp_path: Path) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def meta_filter(method: str, meta: dict[str, Any]) -> dict[str, Any]:
        seen.append((method, dict(meta)))
        meta.pop("tenant", None)  # a key the agent trusts: dropped
        return {**meta, "tenant": "forced"} if method == "session/new" else meta

    provider = _provider(tmp_path, forward_meta=True, meta_filter=meta_filter)
    session = await provider.create_session(context(tmp_path / "ws", meta=SENT))
    try:
        await _turn(session, "hello", SENT)
    finally:
        await session.aclose()
    log = tmp_path / "log"
    assert [m for m, _ in seen] == ["session/new", "session/prompt"]
    assert "ahp-py/origin" not in seen[0][1]  # the library's own keys never reach the filter
    [new] = _requests(log, "session/new")
    assert new["_meta"] == {"trace": {"id": "t-1"}, "tenant": "forced"}
    [prompt] = _requests(log, "session/prompt")
    assert "tenant" not in prompt["_meta"]


async def test_a_filter_that_empties_the_meta_sends_none(tmp_path: Path) -> None:
    provider = _provider(tmp_path, forward_meta=True, meta_filter=lambda m, meta: {})
    session = await provider.create_session(context(tmp_path / "ws", meta=SENT))
    try:
        await _turn(session, "hello", SENT)
    finally:
        await session.aclose()
    log = tmp_path / "log"
    assert all("_meta" not in p for p in _requests(log, "session/new"))
    assert all("_meta" not in p for p in _requests(log, "session/prompt"))


async def test_a_filter_that_raises_forwards_nothing(tmp_path: Path) -> None:
    def broken(method: str, meta: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")

    provider = _provider(tmp_path, forward_meta=True, meta_filter=broken)
    session = await provider.create_session(context(tmp_path / "ws", meta=SENT))
    try:
        await _turn(session, "hello", SENT)
    finally:
        await session.aclose()
    log = tmp_path / "log"
    assert all("_meta" not in p for p in _requests(log, "session/new"))
    assert all("_meta" not in p for p in _requests(log, "session/prompt"))


async def test_only_the_library_namespace_is_never_forwarded(tmp_path: Path) -> None:
    provider = _provider(tmp_path, forward_meta=True)
    session = await provider.create_session(context(tmp_path / "ws", meta={"ahp-py/origin": {}}))
    try:
        await _turn(session, "hello", {"ahp-py/flow": {"x": 1}})
    finally:
        await session.aclose()
    log = tmp_path / "log"
    assert all("_meta" not in p for p in _requests(log, "session/new"))
    assert all("_meta" not in p for p in _requests(log, "session/prompt"))


async def test_a_restored_sessions_open_meta_reaches_resume_not_the_create_meta(
    tmp_path: Path,
) -> None:
    provider = _provider(tmp_path, forward_meta=True)
    ws = tmp_path / "ws"
    first = await provider.create_session(context(ws, meta={"tenant": "created"}))
    try:
        await _turn(first, "hello")
        state = await provider.resume_state_of(first)
    finally:
        await first.aclose()
    again = await provider.resume_session(
        context(ws, resume_state=state, meta={"tenant": "opened"})
    )
    try:
        await _turn(again, "hello again")
    finally:
        await again.aclose()
    log = tmp_path / "log"
    [new] = _requests(log, "session/new")
    assert new["_meta"] == {"tenant": "created"}
    [resumed] = _requests(log, "session/resume")
    assert resumed["_meta"] == {"tenant": "opened"}


async def test_a_resumed_session_without_forwarding_sends_no_meta(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    ws = tmp_path / "ws"
    first = await provider.create_session(context(ws))
    try:
        await _turn(first, "hello")
        state = await provider.resume_state_of(first)
    finally:
        await first.aclose()
    again = await provider.resume_session(context(ws, resume_state=state, meta={"tenant": "x"}))
    try:
        await _turn(again, "hello again")
    finally:
        await again.aclose()
    assert all("_meta" not in p for p in _requests(tmp_path / "log", "session/resume"))


async def test_a_real_client_meta_reaches_the_agent_through_the_host(tmp_path: Path) -> None:
    provider = _provider(tmp_path, forward_meta=True)
    host = Host(provider, LoopbackSingleUserPolicy())
    client_side, host_side = memory_pair()
    serving = asyncio.create_task(host.serve(host_side))
    try:
        async with connect(transport=client_side) as client:
            session = await client.create_session(
                provider="acp", cwd=str(tmp_path / "ws"), meta={"tenant": "acme"}
            )
            chat = await session.chat()
            await chat.prompt("hello", meta={"trace": "t-9"})
    finally:
        await host.aclose()
        serving.cancel()
    log = tmp_path / "log"
    [new] = _requests(log, "session/new")
    assert new["_meta"] == {"tenant": "acme"}
    [prompt] = _requests(log, "session/prompt")
    assert prompt["_meta"] == {"trace": "t-9"}


def test_the_config_keys_are_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options({"command": ["agent"], "forward_meta": True}, roots, tmp_path)
    assert isinstance(provider, AcpProvider)
    assert provider.spec.forward_meta is True
    assert provider_from_options({"command": ["agent"]}, roots, tmp_path).spec.forward_meta is False
    with pytest.raises(ConfigError):
        provider_from_options({"command": ["agent"], "forward_meta": "yes"}, roots, tmp_path)
    with pytest.raises(ConfigError):
        provider_from_options({"command": ["agent"], "meta_filter": "no"}, roots, tmp_path)


def test_the_screen_drops_every_reserved_namespace_before_and_after_the_filter() -> None:
    from ahp_host_acp.meta import screen

    sent = {
        "tenant": "acme",
        "ahp-py/origin": 1,
        "ahp-gateway/spawnedBy": "forged",
        "x-keep": 1,
    }
    assert screen("m", sent, True, None) == {"tenant": "acme", "x-keep": 1}
    seen: list[dict[str, Any]] = []

    def adds(_method: str, meta: dict[str, Any]) -> dict[str, Any]:
        seen.append(dict(meta))
        return {**meta, "ahp-py/structuredOutput": {"f": 1}, "ahp-gateway/failedNodes": ["n"]}

    assert screen("m", sent, True, adds) == {"tenant": "acme", "x-keep": 1}
    assert seen == [{"tenant": "acme", "x-keep": 1}]
    assert screen("m", {"ahp-gateway/spawnedBy": "x"}, True, None) is None
    only_reserved = screen("m", {"a": 1}, True, lambda _m, _k: {"ahp-py/x": 1})
    assert only_reserved is None
