"""Client input on worker chats: steering only, and a provider can refuse it.

A worker chat (`SessionPublisher.open_tool_chat`) runs turns through
`ProviderChat.run_turn`. A client may steer the running turn, nothing else.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.core.policy import Policy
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
    interactivity: str = "full"
    gate: bool = False
    steered: list[str] = field(default_factory=list)
    steered_ids: list[str | None] = field(default_factory=list)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    opened: asyncio.Event = field(default_factory=asyncio.Event)
    worker: str = ""
    #: What `unsteer` answers; ``None`` leaves the session without `unsteer`.
    retract: bool | None = None
    unsteered: list[str] = field(default_factory=list)
    #: `unsteer` waits for `proceed` (or for the host to give up) before answering.
    stall: bool = False
    fail: bool = False
    asked: asyncio.Event = field(default_factory=asyncio.Event)
    proceed: asyncio.Event = field(default_factory=asyncio.Event)


class _WorkerSession(EchoSession):
    """Opens a worker chat during its turn and holds a turn on it."""

    def __init__(self, context: AgentSessionContext, knobs: _Knobs) -> None:
        super().__init__(context)
        self._knobs = knobs

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        publisher = self.context.publisher
        assert publisher is not None
        chat = await publisher.open_tool_chat(
            "Worker", tool_call_id="t1", interactivity=self._knobs.interactivity
        )
        self._knobs.worker = chat.resource

        async def run(inner: TurnSink) -> None:
            await self._knobs.release.wait()

        await chat.run_turn("work", run)
        self._knobs.opened.set()

    async def steer(
        self, chat_uri: str, message: UserMessage, *, message_id: str | None = None
    ) -> bool:
        self._knobs.steered.append(message.text)
        self._knobs.steered_ids.append(message_id)
        return True

    def steering_rejection(self, chat_uri: str) -> str | None:
        return "no steering today" if self._knobs.gate else None


class _RetractingSession(_WorkerSession):
    async def unsteer(self, chat_uri: str, message_id: str) -> bool:
        self._knobs.unsteered.append(message_id)
        self._knobs.asked.set()
        if self._knobs.fail:
            raise RuntimeError("the agent broke")
        if self._knobs.stall:
            await self._knobs.proceed.wait()
        return bool(self._knobs.retract)


class _WorkerProvider(EchoProvider):
    def __init__(self, knobs: _Knobs) -> None:
        super().__init__()
        self._knobs = knobs

    async def create_session(self, context: AgentSessionContext) -> EchoSession:
        if self._knobs.retract is None:
            return _WorkerSession(context, self._knobs)
        return _RetractingSession(context, self._knobs)


async def _connect(host: Host, client_id: str, user: str | None = None) -> FakeClient:
    client_transport, server_transport = memory_pair()
    headers = {"x-user": user} if user else None
    task = asyncio.create_task(host.serve(server_transport, headers=headers))
    client = FakeClient(client_transport)
    client.serve_task = task  # type: ignore[attr-defined]
    await client.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": client_id,
            "protocolVersions": ["1.0.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    return client


async def _start(
    interactivity: str,
    retract: bool | None = None,
    policy: Policy | None = None,
    user: str | None = None,
) -> tuple[Host, FakeClient, _Knobs]:
    knobs = _Knobs(interactivity=interactivity, retract=retract)
    host = Host(_WorkerProvider(knobs), policy or LoopbackSingleUserPolicy())
    client = await _connect(host, "c1", user)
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
                "turnId": "p1",
                "startedAt": "2026-01-01T00:00:00Z",
                "message": {"text": "go"},
            },
        },
    )
    await asyncio.wait_for(knobs.opened.wait(), 5)
    await client.request("subscribe", {"channel": knobs.worker})
    return host, client, knobs


async def _rejection(client: FakeClient, channel: str, seq: int, action: dict[str, Any]) -> Any:
    """Dispatch *action* and return the echoed envelope's `rejectionReason`."""
    await client.notify("dispatchAction", {"channel": channel, "clientSeq": seq, "action": action})

    def echoed() -> bool:
        return any((e.get("origin") or {}).get("clientSeq") == seq for e in client.actions(channel))

    await client.collect_until(echoed, timeout=5.0)
    (envelope,) = [
        e for e in client.actions(channel) if (e.get("origin") or {}).get("clientSeq") == seq
    ]
    return envelope.get("rejectionReason")


def _set(kind: str, text: str = "left") -> dict[str, Any]:
    return {
        "type": "chat/pendingMessageSet",
        "kind": kind,
        "id": "m1",
        "message": {"text": text},
    }


async def test_full_worker_chat_takes_steering() -> None:
    host, client, knobs = await _start("full")
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(
            lambda: (
                bool(knobs.steered)
                and not (host.sequencer.state_of(knobs.worker) or {}).get("queuedMessages")
            ),
            timeout=5.0,
        )
        assert knobs.steered == ["left"]
        assert knobs.steered_ids == ["m1"]  # the pending entry's id reached the provider
        assert not (host.sequencer.state_of(knobs.worker) or {}).get("queuedMessages")
    finally:
        knobs.release.set()
        await host.aclose()


async def test_read_only_worker_chat_refuses_steering() -> None:
    host, client, knobs = await _start("read-only")
    try:
        reason = await _rejection(client, knobs.worker, 2, _set("steering"))
        assert reason == "this worker chat is read-only"
        assert knobs.steered == []
    finally:
        knobs.release.set()
        await host.aclose()


async def test_provider_can_refuse_steering() -> None:
    host, client, knobs = await _start("full")
    try:
        knobs.gate = True
        reason = await _rejection(client, knobs.worker, 2, _set("steering"))
        assert reason == "no steering today"
        assert knobs.steered == []
    finally:
        knobs.release.set()
        await host.aclose()


async def test_client_cannot_start_a_turn_on_a_worker_chat() -> None:
    host, client, knobs = await _start("full")
    try:
        reason = await _rejection(
            client,
            knobs.worker,
            2,
            {
                "type": "chat/turnStarted",
                "turnId": "x",
                "startedAt": "2026-01-01T00:00:00Z",
                "message": {"text": "hi"},
            },
        )
        assert reason == "a worker chat's turns are started by its agent"
    finally:
        knobs.release.set()
        await host.aclose()


async def test_worker_chat_takes_no_queued_message() -> None:
    host, client, knobs = await _start("full")
    try:
        reason = await _rejection(client, knobs.worker, 2, _set("queued"))
        assert reason == "a worker chat takes only steering messages"
    finally:
        knobs.release.set()
        await host.aclose()


async def test_steering_after_the_worker_turn_ended_is_refused() -> None:
    host, client, knobs = await _start("full")
    try:
        knobs.release.set()

        def ended() -> bool:
            state = host.sequencer.state_of(knobs.worker) or {}
            return state.get("activeTurn") is None and bool(state.get("turns"))

        await client.collect_until(ended, timeout=5.0)
        reason = await _rejection(client, knobs.worker, 2, _set("steering"))
        assert reason == "no turn is running in this worker chat to steer"
    finally:
        await host.aclose()


def _removed(kind: str = "steering") -> dict[str, Any]:
    return {"type": "chat/pendingMessageRemoved", "kind": kind, "id": "m1"}


async def _steer_and_remove(retract: bool | None) -> tuple[Any, _Knobs, dict[str, Any]]:
    host, client, knobs = await _start("full", retract)
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(
            lambda: (
                bool(knobs.steered)
                and not (host.sequencer.state_of(knobs.worker) or {}).get("queuedMessages")
            ),
            timeout=5.0,
        )
        reason = await _rejection(client, knobs.worker, 3, _removed())
        return reason, knobs, host.sequencer.state_of(knobs.worker) or {}
    finally:
        knobs.release.set()
        await host.aclose()


async def test_removing_a_forwarded_steering_message_succeeds_when_the_agent_retracts() -> None:
    reason, knobs, state = await _steer_and_remove(True)
    assert reason is None
    assert knobs.unsteered == ["m1"]
    assert not state.get("queuedMessages")


async def test_removing_a_forwarded_steering_message_fails_when_the_agent_used_it() -> None:
    reason, knobs, _ = await _steer_and_remove(False)
    assert knobs.unsteered == ["m1"]
    assert reason is not None


async def test_removing_a_forwarded_steering_message_is_refused_without_unsteer() -> None:
    reason, knobs, _ = await _steer_and_remove(None)
    assert knobs.unsteered == []
    assert reason is not None


async def test_a_retracted_message_cannot_be_retracted_twice() -> None:
    host, client, knobs = await _start("full", True)
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        assert await _rejection(client, knobs.worker, 3, _removed()) is None
        assert await _rejection(client, knobs.worker, 4, _removed()) is not None
        assert knobs.unsteered == ["m1"]
    finally:
        knobs.release.set()
        await host.aclose()


class _NoRemovals(OwnedSessionPolicy):
    """Drivers may do everything except remove a pending message."""

    def may_dispatch(self, info: Any, channel: str, action: Any) -> bool:
        if action.get("type") == "chat/pendingMessageRemoved" and self.principal_of(info) == "dan":
            return False
        return super().may_dispatch(info, channel, action)


async def test_only_a_client_allowed_to_remove_can_retract_a_forwarded_message() -> None:
    policy = _NoRemovals(principal_from_header("x-user"))
    host, owner, knobs = await _start("full", True, policy, "alice")
    try:
        policy.grant("echo:/ws-1", Grantee("principal", "vic"), "view")
        policy.grant("echo:/ws-1", Grantee("principal", "dan"), "drive")
        viewer = await _connect(host, "c2", "vic")
        driver = await _connect(host, "c3", "dan")
        for other in (viewer, driver):
            await other.request("subscribe", {"channel": knobs.worker})
        assert await _rejection(owner, knobs.worker, 2, _set("steering")) is None
        await owner.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        assert await _rejection(viewer, knobs.worker, 1, _removed()) is not None
        assert await _rejection(driver, knobs.worker, 1, _removed()) is not None
        assert knobs.unsteered == []
        assert await _rejection(owner, knobs.worker, 3, _removed()) is None
        assert knobs.unsteered == ["m1"]
    finally:
        knobs.release.set()
        await host.aclose()


async def test_a_removal_the_agent_never_answers_is_refused_and_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ahp_host.core.host._UNSTEER_TIMEOUT", 0.05)
    host, client, knobs = await _start("full", True)
    knobs.stall = True
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        reason = await _rejection(client, knobs.worker, 3, _removed())
        assert reason is not None
        assert "in time" in reason
        knobs.stall = False
        assert await _rejection(client, knobs.worker, 4, _removed()) is None
        assert knobs.unsteered == ["m1", "m1"]
    finally:
        knobs.release.set()
        await host.aclose()


async def test_two_removals_of_one_forwarded_message_ask_the_agent_once() -> None:
    host, client, knobs = await _start("full", True)
    knobs.stall = True
    try:
        other = await _connect(host, "c2")
        await other.request("subscribe", {"channel": knobs.worker})
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        first = asyncio.create_task(_rejection(client, knobs.worker, 3, _removed()))
        await asyncio.wait_for(knobs.asked.wait(), 5)
        assert await _rejection(other, knobs.worker, 1, _removed()) is not None
        knobs.stall = False
        knobs.proceed.set()
        assert await first is None
        assert knobs.unsteered == ["m1"]
    finally:
        knobs.release.set()
        await host.aclose()


async def test_a_refused_retraction_keeps_the_message_retractable() -> None:
    host, client, knobs = await _start("full", False)
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        assert await _rejection(client, knobs.worker, 3, _removed()) is not None
        knobs.retract = True
        assert await _rejection(client, knobs.worker, 4, _removed()) is None
        assert knobs.unsteered == ["m1", "m1"]
    finally:
        knobs.release.set()
        await host.aclose()


async def test_a_raising_agent_leaves_the_message_retractable() -> None:
    host, client, knobs = await _start("full", True)
    knobs.fail = True
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        assert await _rejection(client, knobs.worker, 3, _removed()) is not None
        knobs.fail = False
        assert await _rejection(client, knobs.worker, 4, _removed()) is None
    finally:
        knobs.release.set()
        await host.aclose()


async def test_without_unsteer_a_delivered_message_is_refused_as_it_always_was() -> None:
    host, client, knobs = await _start("full", None)
    try:
        assert await _rejection(client, knobs.worker, 2, _set("steering")) is None
        await client.collect_until(lambda: bool(knobs.steered), timeout=5.0)
        reason = await _rejection(client, knobs.worker, 3, _removed())
        assert reason == "that pending message was already delivered to the agent"
        assert not any(host._sessions["echo:/ws-1"].steered.values())
        unknown = {"type": "chat/pendingMessageRemoved", "kind": "steering", "id": "nope"}
        assert await _rejection(client, knobs.worker, 4, unknown) == (
            "no pending message with that id and kind"
        )
    finally:
        knobs.release.set()
        await host.aclose()
