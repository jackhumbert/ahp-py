"""A permission request's `_meta` reaches clients, and a client's decision `_meta` the agent."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ahp_client import Client, Delta, ToolCallReady, connect
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.provider.base import ReportsAgentMeta, UserMessage
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host_acp.provider import AcpProvider, AgentSpec

from .fakes import FAKE_AGENT, RecordingSink, context
from .hosting import Wire, open_session, shut, state, text_of

ASKED = {"check": "shell", "nonce": "n-1", "secret": "s"}
DECISION = {"choice": "once", "ahp-py/origin": "x", "token": "t-9", "note": {"k": 1}}


def _provider(tmp_path: Path, **spec: Any) -> AcpProvider:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return AcpProvider(ws, AgentSpec(FAKE_AGENT, env={}, **spec))


@asynccontextmanager
async def _client(
    host: Host, tmp_path: Path, headers: dict[str, str] | None = None
) -> AsyncIterator[tuple[Client, Any]]:
    client_side, host_side = memory_pair()
    serving = asyncio.create_task(host.serve(host_side, peer="proxy", headers=headers or {}))
    try:
        async with connect(transport=client_side) as client:
            session = await client.create_session(provider="acp", cwd=str(tmp_path / "ws"))
            yield client, await session.chat()
    finally:
        serving.cancel()


async def _ask(
    chat: Any, *, meta: dict[str, Any] | None, seen: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Run ``permmeta``, answering the confirmation with *meta*; the agent's report."""
    said = ""
    async for event in chat.prompt("permmeta"):
        if isinstance(event, ToolCallReady):
            if seen is not None:
                seen.append(event.meta)
            event.approve(option_id="once", meta=meta)
        elif isinstance(event, Delta):
            said += event.text
    report: dict[str, Any] = json.loads(said)
    return report


async def test_both_directions_round_trip_when_enabled(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    host = Host(
        _provider(tmp_path, forward_meta=True, forward_agent_meta=True), LoopbackSingleUserPolicy()
    )
    try:
        async with _client(host, tmp_path) as (_c, chat):
            report = await _ask(chat, meta=DECISION, seen=seen)
    finally:
        await host.aclose()
    # The ahp-py/ key is dropped on both legs.
    assert seen == [{"check": "shell", "nonce": "n-1", "secret": "s"}]
    assert report == {"chose": "once", "meta": {"choice": "once", "token": "t-9", "note": {"k": 1}}}


async def test_nothing_crosses_by_default(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    host = Host(_provider(tmp_path), LoopbackSingleUserPolicy())
    try:
        async with _client(host, tmp_path) as (_c, chat):
            report = await _ask(chat, meta=DECISION, seen=seen)
    finally:
        await host.aclose()
    assert seen == [{}]
    assert report == {"chose": "once", "meta": None}


async def test_each_direction_has_its_own_option(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    host = Host(_provider(tmp_path, forward_meta=True), LoopbackSingleUserPolicy())
    try:
        async with _client(host, tmp_path) as (_c, chat):
            report = await _ask(chat, meta=DECISION, seen=seen)
    finally:
        await host.aclose()
    assert seen == [{}]  # forward_agent_meta is off: the request's _meta stays with the agent
    assert report["meta"] == {"choice": "once", "token": "t-9", "note": {"k": 1}}

    seen = []
    host = Host(_provider(tmp_path, forward_agent_meta=True), LoopbackSingleUserPolicy())
    try:
        async with _client(host, tmp_path) as (_c, chat):
            report = await _ask(chat, meta=DECISION, seen=seen)
    finally:
        await host.aclose()
    assert seen == [ASKED]
    assert report["meta"] is None  # forward_meta is off: the decision's _meta stays here


async def test_the_filter_drops_a_key_each_way(tmp_path: Path) -> None:
    calls: list[str] = []

    def meta_filter(method: str, meta: dict[str, Any]) -> dict[str, Any]:
        calls.append(method)
        return {k: v for k, v in meta.items() if k not in ("secret", "token")}

    seen: list[dict[str, Any]] = []
    host = Host(
        _provider(tmp_path, forward_meta=True, forward_agent_meta=True, meta_filter=meta_filter),
        LoopbackSingleUserPolicy(),
    )
    try:
        async with _client(host, tmp_path) as (_c, chat):
            report = await _ask(chat, meta=DECISION, seen=seen)
    finally:
        await host.aclose()
    assert seen == [{"check": "shell", "nonce": "n-1"}]
    assert report["meta"] == {"choice": "once", "note": {"k": 1}}
    assert "session/request_permission" in calls
    assert "session/request_permission:result" in calls


async def _wire(host: Host, user: str) -> tuple[Wire, asyncio.Task[None]]:
    client, server = memory_pair()
    serving = asyncio.create_task(host.serve(server, peer="proxy", headers={"x-user": user}))
    wire = Wire(host, client)
    response = await wire.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": f"c-{user}",
            "protocolVersions": ["1.0.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    assert "result" in response, response
    return wire, serving


async def test_a_client_that_may_not_confirm_cannot_put_meta_on_the_answer(tmp_path: Path) -> None:
    uri = "ahp-session:/s1"
    policy = OwnedSessionPolicy(principal_from_header("x-user"))
    host = Host(_provider(tmp_path, forward_meta=True, forward_agent_meta=True), policy)
    alice, alice_serving = await _wire(host, "alice")
    bob, bob_serving = await _wire(host, "bob")
    try:
        chat = await open_session(alice, uri, "acp", cwd=str(tmp_path / "ws"))
        policy.grant(uri, Grantee("principal", "bob"), "view")
        for channel in (uri, chat):
            await bob.request("subscribe", {"channel": channel})
        await alice.dispatch(
            chat,
            {
                "type": "chat/turnStarted",
                "turnId": "t1",
                "startedAt": "1970-01-01T00:00:01.000Z",
                "message": {"text": "permmeta", "origin": {"kind": "user"}},
            },
        )
        assert await alice.until(
            lambda: any(
                e.get("kind") == "toolConfirmation"
                for e in state(host, uri).get("inputNeeded") or []
            )
        )
        confirm = {
            "type": "chat/toolCallConfirmed",
            "turnId": "t1",
            "toolCallId": "call_m",
            "approved": True,
            "confirmed": "user-action",
            "selectedOptionId": "once",
        }
        await bob.dispatch(chat, {**confirm, "_meta": {"choice": "spoofed"}})
        assert await bob.until(
            lambda: any(
                (f.get("params") or {}).get("rejectionReason")
                and (f["params"].get("origin") or {}).get("clientId") == "c-bob"
                for f in bob.frames
            )
        )
        assert any(
            e.get("kind") == "toolConfirmation" for e in state(host, uri).get("inputNeeded") or []
        ), "the refused answer resolved the confirmation"
        await alice.dispatch(chat, confirm)

        def done() -> dict[str, Any] | None:
            turns = state(host, chat).get("turns", [])
            return next((t for t in turns if t.get("id") == "t1"), None)

        assert await alice.until(lambda: done() is not None), state(host, chat)
        turn = done()
        assert turn is not None
        report = json.loads(text_of(turn))
    finally:
        await shut(host, bob, bob_serving)
        await shut(host, alice, alice_serving)
    assert report == {"chose": "once", "meta": None}


async def test_a_sink_that_is_not_reports_agent_meta_gets_no_request_meta(tmp_path: Path) -> None:
    provider = _provider(tmp_path, forward_agent_meta=True)
    session = await provider.create_session(context(tmp_path / "ws"))
    sink = RecordingSink()
    try:
        await session.send_user_message(UserMessage(text="permmeta"), sink)
    finally:
        await session.aclose()
    assert not isinstance(sink, ReportsAgentMeta)
    [asked] = sink.confirmations
    assert asked.meta is None
