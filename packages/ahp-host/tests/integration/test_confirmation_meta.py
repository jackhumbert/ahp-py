"""`_meta` on a tool confirmation, both ways.

The provider's `ToolConfirmation.meta` is the `_meta` of the `chat/toolCallReady` action, which
the reducer keeps on the pending call (state, so it replays). The answering client's `_meta` on
`chat/toolCallConfirmed` reaches the provider once, as `ToolConfirmationOutcome.meta`, without
its ``ahp-py/`` keys, and only from a client the policy lets dispatch the action.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.core.policy import LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider
from ahp_host.provider.base import (
    AgentSessionContext,
    ToolConfirmation,
    ToolConfirmationOutcome,
    TurnSink,
    UserMessage,
)
from ahp_host.provider.echo import EchoSession
from tests.unit.hosting import Wire, finished, state, turn_started

pytestmark = pytest.mark.anyio

_URI = "ahp-session:/s1"
_ASKED = {"check": "fs.write", "nonce": "n-1"}
_DECISION = {"choice": "once", "ahp-py/origin": "x", "note": {"k": 1}}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class AskingSession(EchoSession):
    def __init__(
        self, context: AgentSessionContext, provider: AskingProvider, call_meta: bool
    ) -> None:
        super().__init__(context)
        self.provider = provider
        self.call_meta = call_meta

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        if self.call_meta:
            await sink.tool_call_started("tc-1", "t", {}, meta={"own": 1})
        else:
            await sink.tool_call_started("tc-1", "t", {})
        self.provider.confirmation = await sink.confirm_tool_call(
            ToolConfirmation(
                call_id="tc-1", name="t", invocation_message="run?", meta=self.provider.ask_meta
            )
        )
        await sink.tool_call_completed(
            "tc-1", {"content": [{"type": "text", "text": "ok"}]}, success=True
        )
        await sink.text_delta("done")


class AskingProvider(EchoProvider):
    def __init__(
        self, ask_meta: Mapping[str, Any] | None = _ASKED, call_meta: bool = False
    ) -> None:
        super().__init__()
        self.ask_meta = ask_meta
        self.call_meta = call_meta
        self.confirmation: ToolConfirmationOutcome | None = None

    async def create_session(self, context: AgentSessionContext) -> AskingSession:
        return AskingSession(context, self, self.call_meta)


async def _connect(host: Host, user: str) -> tuple[Wire, asyncio.Task[None]]:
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
    wire.initialized = dict(response["result"])
    return wire, serving


def _confirm(**extra: Any) -> dict[str, Any]:
    return {
        "type": "chat/toolCallConfirmed",
        "turnId": "t1",
        "toolCallId": "tc-1",
        "approved": True,
        "confirmed": "user-action",
        **extra,
    }


def _call(host: Host, chat: str) -> dict[str, Any]:
    st = state(host, chat)
    turn = st.get("activeTurn") or st["turns"][-1]
    parts = turn.get("responseParts") or []
    return next(p["toolCall"] for p in parts if p.get("kind") == "toolCall")


async def _asked(host: Host, owner: Wire, others: list[Wire]) -> str:
    response = await owner.request("createSession", {"channel": _URI, "provider": "echo"})
    assert "error" not in response, response
    assert await owner.until(lambda: state(host, _URI).get("lifecycle") == "ready")
    for wire in [owner, *others]:
        await wire.request("subscribe", {"channel": _URI})
    chat: str = state(host, _URI)["defaultChat"]
    for wire in [owner, *others]:
        await wire.request("subscribe", {"channel": chat})
    await owner.dispatch(chat, turn_started("t1"))
    assert await owner.until(
        lambda: any(
            e.get("kind") == "toolConfirmation" for e in state(host, _URI).get("inputNeeded") or []
        )
    )
    return chat


async def test_request_meta_is_on_the_call_and_decision_meta_reaches_the_provider() -> None:
    provider = AskingProvider(call_meta=True)
    host = Host(provider, LoopbackSingleUserPolicy())
    owner, serving = await _connect(host, "alice")
    try:
        chat = await _asked(host, owner, [])
        ready = _call(host, chat)
        assert ready["status"] == "pending-confirmation"
        # What the call already carried is kept under the question's keys.
        assert ready["_meta"] == {"own": 1, **_ASKED}
        entry = state(host, _URI)["inputNeeded"][0]
        assert entry["toolCall"]["_meta"] == {"own": 1, **_ASKED}
        assert owner.actions(chat, "chat/toolCallReady")[0]["_meta"] == {"own": 1, **_ASKED}

        # The client also tries to overwrite the agent's key and to plant a library key.
        await owner.dispatch(chat, _confirm(_meta={**_DECISION, "check": "spoofed"}))
        assert await owner.until(lambda: finished(host, chat, "t1")), state(host, chat)
        expected = {"own": 1, **_ASKED, "choice": "once", "note": {"k": 1}}
        assert _call(host, chat)["_meta"] == expected
        late, late_serving = await _connect(host, "alice")
        try:
            snapshot = await late.request("subscribe", {"channel": chat})
        finally:
            await late.close()
            late_serving.cancel()
        assert "n-1" in json.dumps(snapshot), "the snapshot should hold the call"
        assert "ahp-py/origin" not in json.dumps(snapshot)
        assert "spoofed" not in json.dumps(snapshot)
    finally:
        await owner.close()
        serving.cancel()
        await host.aclose()
    assert provider.confirmation is not None
    assert provider.confirmation.meta == {"choice": "once", "note": {"k": 1}, "check": "spoofed"}


async def test_no_meta_is_none_on_both_sides() -> None:
    provider = AskingProvider(ask_meta=None)
    host = Host(provider, LoopbackSingleUserPolicy())
    owner, serving = await _connect(host, "alice")
    try:
        chat = await _asked(host, owner, [])
        assert "_meta" not in _call(host, chat)
        assert not owner.actions(chat, "chat/toolCallReady")[0].get("_meta")
        await owner.dispatch(chat, _confirm())
        assert await owner.until(lambda: finished(host, chat, "t1")), state(host, chat)
    finally:
        await owner.close()
        serving.cancel()
        await host.aclose()
    assert provider.confirmation is not None
    assert provider.confirmation.meta is None


async def test_a_client_that_may_not_confirm_cannot_inject_meta() -> None:
    policy = OwnedSessionPolicy(principal_from_header("x-user"))
    provider = AskingProvider()
    host = Host(provider, policy)
    alice, alice_serving = await _connect(host, "alice")
    bob, bob_serving = await _connect(host, "bob")
    try:
        response = await alice.request("createSession", {"channel": _URI, "provider": "echo"})
        assert "error" not in response, response
        assert await alice.until(lambda: state(host, _URI).get("lifecycle") == "ready")
        policy.grant(_URI, Grantee("principal", "bob"), "view")
        for wire in (alice, bob):
            await wire.request("subscribe", {"channel": _URI})
        chat = state(host, _URI)["defaultChat"]
        for wire in (alice, bob):
            await wire.request("subscribe", {"channel": chat})
        await alice.dispatch(chat, turn_started("t1"))
        assert await alice.until(
            lambda: any(
                e.get("kind") == "toolConfirmation"
                for e in state(host, _URI).get("inputNeeded") or []
            )
        )
        seq = await bob.dispatch(chat, _confirm(_meta={"choice": "spoofed"}))

        def refusal() -> dict[str, Any] | None:
            return next(
                (
                    e
                    for e in bob.envelopes(chat)
                    if (e.get("origin") or {}) == {"clientId": "c-bob", "clientSeq": seq}
                ),
                None,
            )

        assert await bob.until(lambda: refusal() is not None)
        echo = refusal()
        assert echo is not None
        assert echo.get("rejectionReason"), echo
        assert provider.confirmation is None
        assert _call(host, chat)["status"] == "pending-confirmation"
        assert "spoofed" not in str(_call(host, chat).get("_meta"))

        await alice.dispatch(chat, _confirm())
        assert await alice.until(lambda: finished(host, chat, "t1")), state(host, chat)
    finally:
        for wire, serving in ((alice, alice_serving), (bob, bob_serving)):
            await wire.close()
            serving.cancel()
        await host.aclose()
    assert provider.confirmation is not None
    assert provider.confirmation.meta is None


async def test_a_client_with_no_grant_cannot_confirm_or_inject() -> None:
    policy = OwnedSessionPolicy(principal_from_header("x-user"))
    provider = AskingProvider()
    host = Host(provider, policy)
    alice, alice_serving = await _connect(host, "alice")
    carol, carol_serving = await _connect(host, "carol")
    try:
        response = await alice.request("createSession", {"channel": _URI, "provider": "echo"})
        assert "error" not in response, response
        assert await alice.until(lambda: state(host, _URI).get("lifecycle") == "ready")
        await alice.request("subscribe", {"channel": _URI})
        chat = state(host, _URI)["defaultChat"]
        await alice.request("subscribe", {"channel": chat})
        await alice.dispatch(chat, turn_started("t1"))
        assert await alice.until(
            lambda: any(
                e.get("kind") == "toolConfirmation"
                for e in state(host, _URI).get("inputNeeded") or []
            )
        )
        refused = await carol.request("subscribe", {"channel": chat})
        assert "error" in refused
        await carol.dispatch(chat, _confirm(_meta={"choice": "spoofed"}))
        await asyncio.sleep(0.3)
        assert provider.confirmation is None
        assert _call(host, chat)["status"] == "pending-confirmation"
        assert "spoofed" not in json.dumps(_call(host, chat))
    finally:
        for wire, serving in ((alice, alice_serving), (carol, carol_serving)):
            await wire.close()
            serving.cancel()
        await host.aclose()
