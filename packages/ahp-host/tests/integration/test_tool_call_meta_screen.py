"""A client's `_meta` on a tool call, whichever action carries it.

The chat reducer replaces a call's `_meta` with the one on `chat/toolCallConfirmed`,
`...Complete`, `...ResultConfirmed` and `...ContentChanged` (an explicit null clears it). The
host screens the action before it is sequenced: the call's own `_meta` (the agent's, and every
reserved key it holds) is kept, the client's reserved keys (`RESERVED_META_PREFIXES`) are
dropped, and a null never wipes. Asserted on the state every subscriber and replay sees.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host
from ahp_host.core.policy import LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider
from ahp_host.provider.base import (
    AgentSessionContext,
    ToolConfirmation,
    TurnSink,
    UserMessage,
)
from ahp_host.provider.echo import EchoSession
from tests.unit.hosting import Wire, state, turn_started

from .test_client_tool_ownership import _attach, _dispatch, _parked, _send, _session, _tool_call

pytestmark = pytest.mark.anyio

_URI = "ahp-session:/meta-screen"
_AGENT = {
    "ahp-py/structuredOutput": {"agent": True},
    "ahp-gateway/spawnedBy": "agent-node",
    "own": 1,
}
_FORGED = {
    "ahp-py/structuredOutput": {"forged": True},
    "ahp-gateway/spawnedBy": "forged-node",
    "ahp-gateway/failedNodes": ["x"],
    "x-other": "kept",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Holding(EchoSession):
    def __init__(self, context: AgentSessionContext, gate: asyncio.Event) -> None:
        super().__init__(context)
        self.gate = gate

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        await sink.tool_call_started("tc-1", "t", {}, meta=dict(_AGENT))
        await sink.confirm_tool_call(
            ToolConfirmation(call_id="tc-1", name="t", invocation_message="run?")
        )
        await self.gate.wait()


class HoldingProvider(EchoProvider):
    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def create_session(self, context: AgentSessionContext) -> Holding:
        return Holding(context, self.gate)


@pytest.fixture
async def running() -> AsyncIterator[tuple[Host, Wire, str]]:
    provider = HoldingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    client, server = memory_pair()
    serving = asyncio.create_task(host.serve(server))
    wire = Wire(host, client)
    reply = await wire.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": "c1",
            "protocolVersions": ["1.0.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    assert "result" in reply, reply
    await wire.request("createSession", {"channel": _URI, "provider": "echo"})
    assert await wire.until(lambda: state(host, _URI).get("lifecycle") == "ready")
    await wire.request("subscribe", {"channel": _URI})
    chat: str = state(host, _URI)["defaultChat"]
    await wire.request("subscribe", {"channel": chat})
    await wire.dispatch(chat, turn_started("t1"))
    assert await wire.until(lambda: _call(host, chat).get("status") == "pending-confirmation")
    try:
        yield host, wire, chat
    finally:
        provider.gate.set()
        await wire.close()
        serving.cancel()
        await host.aclose()


def _call(host: Host, chat: str) -> dict[str, Any]:
    turn = state(host, chat).get("activeTurn") or {}
    for part in turn.get("responseParts") or []:
        if part.get("kind") == "toolCall":
            call: dict[str, Any] = part["toolCall"]
            return call
    return {}


async def _confirm(wire: Wire, chat: str) -> None:
    await wire.dispatch(
        chat,
        {
            "type": "chat/toolCallConfirmed",
            "turnId": "t1",
            "toolCallId": "tc-1",
            "approved": True,
            "confirmed": "user-action",
        },
    )
    host = wire.host
    assert await wire.until(lambda: _call(host, chat).get("status") == "running")


def _intact(call: dict[str, Any]) -> None:
    meta = call.get("_meta") or {}
    for key, value in _AGENT.items():
        assert meta.get(key) == value, (key, call)
    assert "ahp-gateway/failedNodes" not in meta
    assert "forged" not in str(meta)


@pytest.mark.parametrize("meta", [_FORGED, None])
async def test_confirmed_keeps_the_agents_reserved_keys(
    running: tuple[Host, Wire, str], meta: dict[str, Any] | None
) -> None:
    host, wire, chat = running
    await wire.dispatch(
        chat,
        {
            "type": "chat/toolCallConfirmed",
            "turnId": "t1",
            "toolCallId": "tc-1",
            "approved": True,
            "confirmed": "user-action",
            "_meta": meta,
        },
    )
    assert await wire.until(lambda: _call(host, chat).get("status") == "running")
    _intact(_call(host, chat))


@pytest.mark.parametrize("meta", [_FORGED, None])
async def test_content_changed_keeps_the_agents_reserved_keys(
    running: tuple[Host, Wire, str], meta: dict[str, Any] | None
) -> None:
    host, wire, chat = running
    await _confirm(wire, chat)
    await wire.dispatch(
        chat,
        {
            "type": "chat/toolCallContentChanged",
            "turnId": "t1",
            "toolCallId": "tc-1",
            "content": [{"type": "text", "text": "partial"}],
            "_meta": meta,
        },
    )
    assert await wire.until(lambda: bool(_call(host, chat).get("content")))
    _intact(_call(host, chat))


@pytest.mark.parametrize("meta", [_FORGED, None])
async def test_a_client_tools_complete_and_result_confirmed_carry_no_reserved_keys(
    meta: dict[str, Any] | None,
) -> None:
    """A provider-owned call refuses a client's `...Complete` outright (no tool call awaiting
    it); the call a client does complete is its own client tool, where its reserved keys must
    still not reach state."""
    host = Host(EchoProvider(client_tools=True), LoopbackSingleUserPolicy())
    try:
        client = await _attach(host, "owner")
        _, chat_uri = await _session(host, client, "echo:/meta-client", owner="owner")
        await _send(client, chat_uri)
        await _parked(host, client, chat_uri)
        await _dispatch(
            client,
            chat_uri,
            {
                "type": "chat/toolCallComplete",
                "turnId": "t1",
                "toolCallId": "client-tool-1",
                "result": {"success": True, "pastTenseMessage": "done", "content": []},
                "requiresResultConfirmation": True,
                "_meta": meta,
            },
        )
        await client.collect_until(
            lambda: (
                _tool_call(host, chat_uri).get("status") == "pending-result-confirmation"
                or _tool_call(host, chat_uri).get("status") == "completed"
            ),
            timeout=10.0,
        )
        call = _tool_call(host, chat_uri)
        shown = call.get("_meta") or {}
        assert not [k for k in shown if k.startswith(("ahp-py/", "ahp-gateway/"))], call
        if call["status"] == "pending-result-confirmation":
            await _dispatch(
                client,
                chat_uri,
                {
                    "type": "chat/toolCallResultConfirmed",
                    "turnId": "t1",
                    "toolCallId": "client-tool-1",
                    "approved": True,
                    "_meta": meta,
                },
            )
            await client.collect_until(
                lambda: _tool_call(host, chat_uri).get("status") == "completed", timeout=10.0
            )
            shown = _tool_call(host, chat_uri).get("_meta") or {}
            assert not [k for k in shown if k.startswith(("ahp-py/", "ahp-gateway/"))]
    finally:
        await host.aclose()
