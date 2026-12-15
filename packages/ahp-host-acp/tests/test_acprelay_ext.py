"""`AgentSpec.client_ext_prefixes`: an agent's extension request is relayed to a client."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from ahp_host.provider.base import ClientRelayError, NoRelayClientError, UserMessage

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.client_methods import ExtRequestContext
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingPublisher, RecordingSink, context


class RelayingPublisher(RecordingPublisher):
    """A publisher that implements `RelaysToClients`, answering with *behaviour*."""

    def __init__(self, behaviour: Any) -> None:
        super().__init__()
        self.behaviour = behaviour
        self.relayed: list[tuple[str, dict[str, Any]]] = []

    async def relay_to_client(self, method: str, params: Mapping[str, Any]) -> Any:
        self.relayed.append((method, dict(params)))
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        return self.behaviour


async def _local(ctx: ExtRequestContext, params: dict[str, Any]) -> dict[str, Any]:
    return {"from": "host"}


async def _session(
    tmp_path: Path,
    publisher: RecordingPublisher | None,
    prefixes: tuple[str, ...] = ("_acme/",),
    handlers: dict[str, Any] | None = None,
) -> AcpSession:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    spec = AgentSpec(FAKE_AGENT, env={}, client_ext_prefixes=prefixes, ext_handlers=handlers or {})
    return await AcpProvider(ws, spec).create_session(context(ws, publisher))


async def _ask(session: AcpSession, method: str, params: dict[str, Any] | None = None) -> Any:
    sink = RecordingSink()
    items = [{"method": method, "params": params or {}}]
    await session.send_user_message(UserMessage(text="clients " + json.dumps(items)), sink)
    [got] = json.loads("".join(str(e[1]) for e in sink.events if e[0] == "text"))
    return got


async def test_a_request_is_relayed_and_the_clients_result_returned(tmp_path: Path) -> None:
    publisher = RelayingPublisher({"answer": 42})
    session = await _session(tmp_path, publisher)
    try:
        got = await _ask(session, "_acme/ask", {"q": 1})
    finally:
        await session.aclose()
    assert got == {"answer": 42}
    [(method, params)] = publisher.relayed
    assert method == "_acme/ask"
    assert params["q"] == 1
    assert params["sessionId"]  # the agent's request, as it sent it


async def test_a_client_error_reaches_the_agent_with_its_code_and_message(tmp_path: Path) -> None:
    publisher = RelayingPublisher(ClientRelayError(-32010, "not here", {"k": 1}))
    session = await _session(tmp_path, publisher)
    try:
        got = await _ask(session, "_acme/ask")
    finally:
        await session.aclose()
    assert got["error"]["code"] == -32010
    assert got["error"]["message"] == "not here"


async def test_no_client_is_method_not_found(tmp_path: Path) -> None:
    publisher = RelayingPublisher(NoRelayClientError("_acme/ask"))
    session = await _session(tmp_path, publisher)
    try:
        got = await _ask(session, "_acme/ask")
    finally:
        await session.aclose()
    assert got["error"]["code"] == -32601
    assert len(publisher.relayed) == 1


async def test_a_host_handler_wins_over_the_relay(tmp_path: Path) -> None:
    publisher = RelayingPublisher({"answer": "client"})
    session = await _session(tmp_path, publisher, handlers={"_acme/local": _local})
    try:
        local = await _ask(session, "_acme/local")
        relayed = await _ask(session, "_acme/other")
    finally:
        await session.aclose()
    assert local == {"from": "host"}
    assert relayed == {"answer": "client"}
    assert [m for m, _ in publisher.relayed] == ["_acme/other"]


async def test_a_method_outside_the_prefixes_is_never_relayed(tmp_path: Path) -> None:
    publisher = RelayingPublisher({"answer": 1})
    session = await _session(tmp_path, publisher)
    try:
        other = await _ask(session, "_other/ask")
        standard = await _ask(session, "fs/read_text_file", {"path": "/x"})
    finally:
        await session.aclose()
    assert other["error"]["code"] == -32601
    assert standard["error"]["code"] == -32601
    assert publisher.relayed == []


async def test_nothing_is_relayed_unless_prefixes_are_set(tmp_path: Path) -> None:
    publisher = RelayingPublisher({"answer": 1})
    session = await _session(tmp_path, publisher, prefixes=())
    try:
        got = await _ask(session, "_acme/ask")
    finally:
        await session.aclose()
    assert got["error"]["code"] == -32601
    assert publisher.relayed == []


@pytest.mark.parametrize("publisher", [None, RecordingPublisher()])
async def test_a_host_that_cannot_relay_answers_method_not_found(
    tmp_path: Path, publisher: RecordingPublisher | None
) -> None:
    session = await _session(tmp_path, cast(Any, publisher))
    try:
        got = await _ask(session, "_acme/ask")
    finally:
        await session.aclose()
    assert got["error"]["code"] == -32601


def test_client_ext_prefixes_option_is_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options(
        {"command": ["agent"], "client_ext_prefixes": ["_acme/", "_acme/", "_x/"]}, roots, tmp_path
    )
    assert isinstance(provider, AcpProvider)
    assert provider.spec.client_ext_prefixes == ("_acme/", "_x/")
    for bad in (["acme/"], ["_"], [""], "_acme/", [3]):
        with pytest.raises(ConfigError):
            provider_from_options(
                {"command": ["agent"], "client_ext_prefixes": bad}, roots, tmp_path
            )


class _BlockingPublisher(RelayingPublisher):
    def __init__(self) -> None:
        super().__init__(None)
        self.asked = asyncio.Event()
        self.cancelled = False

    async def relay_to_client(self, method: str, params: Mapping[str, Any]) -> Any:
        self.asked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_a_cancelled_turn_stops_waiting_for_the_client(tmp_path: Path) -> None:
    publisher = _BlockingPublisher()
    session = await _session(tmp_path, publisher)
    sink = RecordingSink()
    items = [{"method": "_acme/ask", "params": {}}]
    turn = asyncio.create_task(
        session.send_user_message(UserMessage(text="clients " + json.dumps(items)), sink)
    )
    try:
        await asyncio.wait_for(publisher.asked.wait(), timeout=10)
        await session.cancel_chat("ahp-chat:/1")
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    assert publisher.cancelled
    # the agent was answered an error, not left waiting
    [got] = json.loads("".join(str(e[1]) for e in sink.events if e[0] == "text"))
    assert got["error"]["code"] == -32800
