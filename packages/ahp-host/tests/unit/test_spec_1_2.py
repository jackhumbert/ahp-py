"""What the unreleased 1.2.0 features this host does not have answer instead."""

from __future__ import annotations

from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.types import AHP_ERROR_CODES, IS_CLIENT_DISPATCHABLE

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider

from .hosting import connect, open_session, shut, state

pytestmark = pytest.mark.anyio

_INVALID_PARAMS = -32602


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(
    "action",
    [
        {
            "type": "root/modelSourceRegisterRequested",
            "modelSourceId": "byok/example",
            "provider": "echo",
            "displayName": "Example",
            "registration": {
                "format": "openaiCompatible",
                "definition": {"endpoint": "https://api.example.com/v1"},
            },
        },
        {"type": "root/modelSourceRemoved", "modelSourceId": "byok/example"},
        {
            "type": "search/queryChanged",
            "query": {"text": "a", "targets": [{"kind": "sessions"}]},
        },
    ],
    ids=lambda action: str(action["type"]),
)
async def test_an_unsupported_client_action_is_rejected(action: dict[str, Any]) -> None:
    """Dispatchable by the generated table, so only the host's own gate stands
    between these and an echo that says they were accepted."""
    assert IS_CLIENT_DISPATCHABLE[action["type"]] is True
    host = Host(EchoProvider(), LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        await wire.request("subscribe", {"channel": ROOT_URI})
        before = state(host, ROOT_URI)
        sent = await wire.dispatch(ROOT_URI, action)
        # A request after the dispatch: its answer means the echo is already in.
        await wire.request("ping", {"channel": ROOT_URI})
        echoes = [
            envelope
            for envelope in wire.envelopes(ROOT_URI)
            if envelope["action"]["type"] == action["type"]
        ]
        assert [echo["origin"]["clientSeq"] for echo in echoes] == [sent]
        assert "does not" in echoes[0]["rejectionReason"]
        assert state(host, ROOT_URI) == before
    finally:
        await shut(host, wire, serving)


async def test_create_search_is_refused_by_name() -> None:
    """Never advertised, and refused with a reason, not `MethodNotFound` (invariant 14)."""
    host = Host(EchoProvider(), LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        assert "search" not in wire.initialized
        response = await wire.request(
            "createSearch",
            {
                "channel": "ahp-search:/s1",
                "query": {"text": "a", "targets": [{"kind": "sessions"}]},
            },
        )
        assert response["error"]["code"] == AHP_ERROR_CODES["PermissionDenied"]
    finally:
        await shut(host, wire, serving)


async def test_fetch_deferred_turns_checks_the_range() -> None:
    """Every turn is already full, so a good range is `{}` and a bad one is refused."""
    host = Host(EchoProvider(), LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        session = "echo:/deferred"
        await open_session(wire, session)
        chat = state(host, session)["defaultChat"]
        for turn in ("t1", "t2"):
            await host.sequencer.publish(
                chat,
                {
                    "type": "chat/turnsLoaded",
                    "turns": [
                        {
                            "id": turn,
                            "message": {"text": "m", "origin": {"kind": "user"}},
                            "responseParts": [],
                            "state": "complete",
                        }
                    ],
                },
            )
        # `turnsLoaded` prepends.
        assert [turn["id"] for turn in state(host, chat)["turns"]] == ["t2", "t1"]

        async def fetch(**params: Any) -> dict[str, Any]:
            return await wire.request("fetchDeferredTurns", {"channel": chat, **params})

        assert (await fetch(turnId="t1"))["result"] == {}
        assert (await fetch(turnId="t2", endTurnId="t1"))["result"] == {}
        assert not [
            envelope
            for envelope in wire.envelopes(chat)
            if envelope["action"]["type"] == "chat/turnsMaterialized"
        ]
        bad: list[dict[str, Any]] = [
            {},
            {"turnId": "nope"},
            {"turnId": "t1", "endTurnId": "nope"},
            {"turnId": "t1", "endTurnId": "t2"},
            {"turnId": "t1", "endTurnId": None},
            {"turnId": "t1", "channel": session},
        ]
        for params in bad:
            assert (await fetch(**params))["error"]["code"] == _INVALID_PARAMS, params
    finally:
        await shut(host, wire, serving)
