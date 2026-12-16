"""`FinishesCancelledTurns`: a stop leaves the turn active until the agent has answered it."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider
from ahp_host.provider.base import AgentSessionContext, TurnSink, UserMessage
from ahp_host.provider.echo import EchoSession

from .test_host_end_to_end import FakeClient

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class _Knobs:
    take_stop: bool = True
    answer_stop: bool = True
    stop_requests: int = 0
    running: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)


class _StoppableSession(EchoSession):
    def __init__(self, context: AgentSessionContext, knobs: _Knobs) -> None:
        super().__init__(context)
        self._knobs = knobs

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        await sink.text_delta("working ")
        self._knobs.running.set()
        await self._knobs.stop.wait()
        await asyncio.sleep(0.1)
        await sink.text_delta("finished the tool")

    async def request_stop(self, chat_uri: str, reason: str | None = None) -> bool:
        self._knobs.stop_requests += 1
        if self._knobs.take_stop and self._knobs.answer_stop:
            self._knobs.stop.set()
        return self._knobs.take_stop


class _Provider(EchoProvider):
    def __init__(self, knobs: _Knobs) -> None:
        super().__init__()
        self._knobs = knobs

    async def create_session(self, context: AgentSessionContext) -> EchoSession:
        return _StoppableSession(context, self._knobs)


async def _start(knobs: _Knobs) -> tuple[Host, FakeClient, str]:
    host = Host(_Provider(knobs), LoopbackSingleUserPolicy())
    client_transport, server_transport = memory_pair()
    task = asyncio.create_task(host.serve(server_transport))
    client = FakeClient(client_transport)
    client.serve_task = task  # type: ignore[attr-defined]
    await client.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": "c1",
            "protocolVersions": ["1.0.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    uri = "echo:/ws-1"
    await client.request("createSession", {"channel": uri, "provider": "echo"})
    await client.collect_until(
        lambda: bool((host.sequencer.state_of(uri) or {}).get("chats")), timeout=10.0
    )
    chat_uri = host._sessions[uri].chat_uri
    await client.request("subscribe", {"channel": chat_uri})
    await client.notify(
        "dispatchAction",
        {
            "channel": chat_uri,
            "clientSeq": 1,
            "action": {
                "type": "chat/turnStarted",
                "turnId": "t1",
                "startedAt": "2026-01-01T00:00:00Z",
                "message": {"text": "go"},
            },
        },
    )
    await asyncio.wait_for(knobs.running.wait(), 5)
    return host, client, chat_uri


async def _cancel(client: FakeClient, chat_uri: str, seq: int) -> Any:
    await client.notify(
        "dispatchAction",
        {
            "channel": chat_uri,
            "clientSeq": seq,
            "action": {"type": "chat/turnCancelled", "turnId": "t1"},
        },
    )

    def echoed() -> bool:
        return any(
            (e.get("origin") or {}).get("clientSeq") == seq for e in client.actions(chat_uri)
        )

    await client.collect_until(echoed, timeout=5.0)
    (envelope,) = [
        e for e in client.actions(chat_uri) if (e.get("origin") or {}).get("clientSeq") == seq
    ]
    return envelope.get("rejectionReason")


def _state(host: Host, chat_uri: str) -> dict[str, Any]:
    return host.sequencer.state_of(chat_uri) or {}


def _turn_text(state: dict[str, Any]) -> str:
    turn = state.get("activeTurn") or (state.get("turns") or [{}])[-1]
    return "".join(str(p.get("content", "")) for p in turn.get("responseParts", []))


async def test_a_stop_keeps_the_turn_running_until_the_agent_finishes() -> None:
    knobs = _Knobs(answer_stop=False)
    host, client, chat_uri = await _start(knobs)
    try:
        reason = await _cancel(client, chat_uri, 2)
        assert reason is not None
        assert "stopping" in reason
        assert knobs.stop_requests == 1
        active = _state(host, chat_uri).get("activeTurn")
        assert active is not None  # the agent has not answered, so the turn is still running
        assert _state(host, chat_uri).get("turns") in (None, [])
        knobs.stop.set()  # the agent's in-flight work ends and it answers
        await client.collect_until(
            lambda: _state(host, chat_uri).get("activeTurn") is None, timeout=5.0
        )
        state = _state(host, chat_uri)
        [turn] = state["turns"]
        assert turn["state"] == "cancelled"
        assert "finished the tool" in _turn_text(state)
    finally:
        await host.aclose()


async def test_a_second_stop_ends_the_turn_at_once() -> None:
    knobs = _Knobs(answer_stop=False)
    host, client, chat_uri = await _start(knobs)
    try:
        assert "stopping" in (await _cancel(client, chat_uri, 2) or "")
        assert _state(host, chat_uri).get("activeTurn") is not None
        assert await _cancel(client, chat_uri, 3) is None
        assert _state(host, chat_uri).get("activeTurn") is None
        assert knobs.stop_requests == 1
    finally:
        await host.aclose()


async def test_an_agent_that_does_not_take_the_stop_is_cancelled_as_before() -> None:
    knobs = _Knobs(take_stop=False)
    host, client, chat_uri = await _start(knobs)
    try:
        assert await _cancel(client, chat_uri, 2) is None
        assert _state(host, chat_uri).get("activeTurn") is None
        [turn] = _state(host, chat_uri)["turns"]
        assert turn["state"] == "cancelled"
        assert knobs.stop_requests == 1
    finally:
        await host.aclose()
