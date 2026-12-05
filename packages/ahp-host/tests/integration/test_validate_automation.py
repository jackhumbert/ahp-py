"""`validateAutomation` (upstream 1.2.0, unreleased).

A side-effect-free preview of what `automation/createRequested` or
`automation/updateRequested` would make of a whole definition: the definition as
the host would store it, and the problems that would stop it being saved.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from ahp_protocol.channels import AUTOMATIONS_URI
from ahp_protocol.types import SPECS

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.core.automations import InMemoryAutomationStore
from ahp_host.provider import EchoProvider

from .test_automations import AUTOMATION, _client, _create, _definition, _entries
from .test_host_end_to_end import FakeClient
from .test_move_chat import _session

pytestmark = pytest.mark.anyio

_CHATS = {"multipleChats": {"fork": True, "sideChat": True}}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def host() -> AsyncIterator[Host]:
    made = Host(
        EchoProvider(capabilities=_CHATS),
        LoopbackSingleUserPolicy(),
        automations=InMemoryAutomationStore(),
    )
    try:
        yield made
    finally:
        await made.aclose()


def _is_valid_result(result: Any) -> bool:
    return not SPECS["ValidateAutomationResult"].validate(result)


async def _validate(client: FakeClient, **params: Any) -> dict[str, Any]:
    return await client.request("validateAutomation", {"channel": AUTOMATIONS_URI, **params})


async def test_validation_is_advertised(host: Host) -> None:
    _, result = await _client(host)
    assert result["automations"]["validate"] == {}


async def test_a_valid_definition_has_no_problems_and_saves_nothing(host: Host) -> None:
    client, _ = await _client(host)
    reply = await _validate(client, definition=_definition())
    assert reply["result"] == {"definition": _definition(), "problems": []}
    assert _is_valid_result(reply["result"])
    assert _entries(host) == []


async def test_a_definition_create_would_refuse_comes_back_with_an_error(host: Host) -> None:
    client, _ = await _client(host)
    definition = _definition(session={"provider": "nobody"})
    reply = await _validate(client, definition=definition)
    result = reply["result"]
    assert result["definition"] == definition
    assert result["problems"] == [
        {"message": "no agent for provider 'nobody'", "severity": "error"}
    ]
    assert _is_valid_result(result)
    assert _entries(host) == []


async def test_a_chat_target_comes_back_pinned_to_its_session(host: Host) -> None:
    client, _ = await _client(host)
    chat = await _session(host, client, "echo:/t-chat")
    target = {"kind": "chat", "chat": chat, "session": "echo:/stale"}
    reply = await _validate(client, definition=_definition(target=target))
    assert reply["result"]["problems"] == []
    assert reply["result"]["definition"]["target"] == {
        "kind": "chat",
        "chat": chat,
        "session": "echo:/t-chat",
    }


async def test_a_missing_chat_target_is_an_error(host: Host) -> None:
    client, _ = await _client(host)
    target = {"kind": "chat", "chat": "ahp-chat:/nowhere"}
    reply = await _validate(client, definition=_definition(target=target))
    assert reply["result"]["problems"] == [
        {"message": "no chat ahp-chat:/nowhere", "severity": "error"}
    ]


async def test_editing_an_existing_automation_checks_the_whole_definition(host: Host) -> None:
    client, _ = await _client(host)
    await _create(client, host, _definition())
    stored = _entries(host)[0]["definition"]
    good = await _validate(client, automation=AUTOMATION, definition=_definition(title="Renamed"))
    assert good["result"]["problems"] == []
    bad = await _validate(client, automation=AUTOMATION, definition=_definition(enabled="yes"))
    assert bad["result"]["problems"] == [
        {"message": "definition.enabled must be a boolean", "severity": "error"}
    ]
    assert _entries(host)[0]["definition"] == stored, "validation saves nothing"


async def test_an_unknown_automation_is_not_found(host: Host) -> None:
    client, _ = await _client(host)
    reply = await _validate(client, automation="ahp-automation:/nope", definition=_definition())
    assert reply["error"]["code"] == -32008


async def test_the_channel_and_definition_are_required(host: Host) -> None:
    client, _ = await _client(host)
    wrong = await client.request(
        "validateAutomation", {"channel": "ahp-root://", "definition": _definition()}
    )
    assert wrong["error"]["code"] == -32602
    missing = await _validate(client)
    assert missing["error"]["code"] == -32602


async def test_a_host_without_automations_refuses() -> None:
    host = Host(EchoProvider(), LoopbackSingleUserPolicy())
    try:
        client, result = await _client(host)
        assert "automations" not in result
        reply = await _validate(client, definition=_definition())
        assert reply["error"]["code"] == -32009
    finally:
        await host.aclose()
