"""`x-createModelResponse` (`ext-model-responses`) against the host, over the in-memory transport.

Same transport as the rest of `tests/integration`: the host's behaviour here does not
depend on the socket, and the websocket path itself is covered by `tests/interop`.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.errors import AhpError
from ahp_protocol.ext.model_responses import (
    CREATE_MODEL_RESPONSE_METHOD,
    initial_model_response_state,
    is_hidden,
    model_response_reducer,
    new_model_response_uri,
    supports_model_responses,
    utility_model,
)
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider, ModelResponseRequest, ModelResponseSink
from ahp_host.provider.base import ModelInfo

pytestmark = pytest.mark.anyio

USER = {"role": "user", "parts": [{"kind": "text", "text": "hello model world"}]}
MODEL = {"id": "echo-1"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Client:
    """A minimal peer that can pipeline: sends are separate from awaiting the answers."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.transport, server = memory_pair()
        self.serve = asyncio.create_task(host.serve(server))
        self._next_id = 0
        self.responses: dict[int, dict[str, Any]] = {}
        self.actions: list[dict[str, Any]] = []
        self._changed = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while (message := await self.transport.receive()) is not None:
            if "method" in message:
                if message["method"] == "action":
                    self.actions.append(message["params"])
            elif "id" in message:
                self.responses[message["id"]] = message
            self._changed.set()

    async def until(self, ready: Callable[[], bool], timeout: float = 5.0) -> None:
        async with asyncio.timeout(timeout):
            while not ready():
                self._changed.clear()
                # Host-side conditions change without a frame, so also re-check on a tick.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), 0.02)

    async def send(self, method: str, params: dict[str, Any]) -> int:
        self._next_id += 1
        await self.transport.send(
            {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        )
        return self._next_id

    async def answer(self, request_id: int) -> dict[str, Any]:
        await self.until(lambda: request_id in self.responses)
        return self.responses[request_id]

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await self.answer(await self.send(method, params))

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self.transport.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def initialize(self, client_id: str = "c1") -> dict[str, Any]:
        response = await self.request(
            "initialize",
            {
                "channel": ROOT_URI,
                "clientId": client_id,
                "protocolVersions": ["1.2.0", "1.0.0"],
                "initialSubscriptions": [ROOT_URI],
            },
        )
        result: dict[str, Any] = response["result"]
        return result

    def channel_actions(self, channel: str) -> list[dict[str, Any]]:
        return [a for a in self.actions if a["channel"] == channel]

    async def finished(self, channel: str) -> dict[str, Any]:
        """The reduced state once the channel's lifecycle is final."""
        state: Any = initial_model_response_state()

        def reduce() -> bool:
            nonlocal state
            state = initial_model_response_state()
            for envelope in self.channel_actions(channel):
                state = model_response_reducer(state, envelope["action"])
            return bool(state["lifecycle"]["status"] != "running")

        await self.until(reduce)
        return dict(state)

    async def close(self) -> None:
        await self.transport.close()
        self.reader.cancel()
        self.serve.cancel()


def params(channel: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "channel": channel,
        "provider": "echo",
        "model": MODEL,
        "messages": [USER],
    }
    base.update(overrides)
    return base


class _Provider(EchoProvider):
    """Echo, with a model-response hook a test can replace."""

    def __init__(self, run: Callable[..., Any] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.run = run
        self.cancelled = asyncio.Event()

    async def run_model_response(
        self, request: ModelResponseRequest, sink: ModelResponseSink
    ) -> None:
        if self.run is None:
            await super().run_model_response(request, sink)
            return
        try:
            await self.run(request, sink)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class _NoModelResponses(EchoProvider):
    """An agent without the capability (`None` opts out of a runtime Protocol member)."""

    run_model_response = None  # type: ignore[assignment]


async def _host(provider: EchoProvider | None = None, policy: Any = None) -> Host:
    return Host(provider or _Provider(), policy or LoopbackSingleUserPolicy())


@pytest.fixture
async def clients() -> AsyncIterator[list[Client]]:
    opened: list[Client] = []
    yield opened
    for client in opened:
        await client.close()
        await client.host.aclose()


async def _connect(clients: list[Client], host: Host, client_id: str = "c1") -> Client:
    client = Client(host)
    clients.append(client)
    await client.initialize(client_id)
    return client


class TestModelResponse:
    async def test_streams_to_completed(self, clients: list[Client]) -> None:
        client = await _connect(clients, await _host())
        channel = new_model_response_uri()
        # Pipelined: the subscribe is sent without waiting for the command.
        created = await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        subscribed = await client.send("subscribe", {"channel": channel})
        assert (await client.answer(created))["result"] == {}
        snapshot = (await client.answer(subscribed))["result"]["snapshot"]
        assert snapshot["resource"] == channel
        assert snapshot["state"] == initial_model_response_state()

        state = await client.finished(channel)
        assert state["parts"] == [
            {"kind": "markdown", "id": "text-1", "content": "hello model world"}
        ]
        assert state["lifecycle"]["status"] == "completed"
        assert state["lifecycle"]["reason"] == "endTurn"
        assert state["lifecycle"]["usage"] == {"inputTokens": 3, "outputTokens": 3}
        # Every action rides the ordinary envelope, in order.
        seqs = [e["serverSeq"] for e in client.channel_actions(channel)]
        assert seqs == sorted(seqs)
        assert seqs[0] > snapshot["fromSeq"]

    async def test_subscribe_may_come_before_the_command(self, clients: list[Client]) -> None:
        client = await _connect(clients, await _host())
        channel = new_model_response_uri()
        subscribed = await client.send("subscribe", {"channel": channel})
        created = await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        assert (await client.answer(created))["result"] == {}
        assert (await client.answer(subscribed))["result"]["snapshot"]["resource"] == channel
        assert (await client.finished(channel))["lifecycle"]["status"] == "completed"

    async def test_a_subscribe_with_no_command_fails_not_found(self, clients: list[Client]) -> None:
        host = await _host()
        host._model_responses.subscribe_wait = 0.05
        client = await _connect(clients, host)
        response = await client.request("subscribe", {"channel": new_model_response_uri()})
        assert response["error"]["code"] == -32008

    async def test_the_channel_is_gone_after_unsubscribe(self, clients: list[Client]) -> None:
        host = await _host()
        client = await _connect(clients, host)
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.send("subscribe", {"channel": channel})
        await client.finished(channel)
        # Completed state stays until the client unsubscribes ...
        assert host.sequencer.has_channel(channel)
        await client.notify("unsubscribe", {"channel": channel})
        await client.until(lambda: not host.sequencer.has_channel(channel))
        assert len(host._model_responses) == 0
        # ... and nothing was kept: no replay log, no session, no listing.
        assert channel not in host.sequencer._log
        listed = await client.request("listSessions", {})
        assert listed["result"]["items"] == []

    async def test_a_tool_call_is_returned_not_run(self, clients: list[Client]) -> None:
        client = await _connect(clients, await _host())
        channel = new_model_response_uri()
        tool = {"name": "lookup", "description": "d", "inputSchema": {"type": "object"}}
        await client.send(
            CREATE_MODEL_RESPONSE_METHOD, params(channel, tools=[tool], toolMode="required")
        )
        await client.send("subscribe", {"channel": channel})
        state = await client.finished(channel)
        assert state["parts"][0]["toolCall"]["toolName"] == "lookup"
        assert state["lifecycle"]["reason"] == "toolCalls"


class TestErrors:
    async def test_unknown_provider(self, clients: list[Client]) -> None:
        client = await _connect(clients, await _host())
        response = await client.request(
            CREATE_MODEL_RESPONSE_METHOD, params(new_model_response_uri(), provider="nope")
        )
        assert response["error"]["code"] == -32002

    @pytest.mark.parametrize(
        "overrides",
        [
            {"model": {"id": "missing"}},
            {"messages": []},
            {"toolMode": "required"},  # no tools
            {"toolMode": "sometimes"},
            {"maxOutputTokens": 0},
            {
                "messages": [
                    {
                        "role": "user",
                        "parts": [{"kind": "data", "data": "AA==", "contentType": "image/png"}],
                    }
                ]
            },  # the model does not take images
        ],
    )
    async def test_invalid_params(self, clients: list[Client], overrides: dict[str, Any]) -> None:
        client = await _connect(clients, await _host())
        response = await client.request(
            CREATE_MODEL_RESPONSE_METHOD, params(new_model_response_uri(), **overrides)
        )
        assert response["error"]["code"] == -32602

    async def test_a_model_without_the_extension_is_invalid_params(
        self, clients: list[Client]
    ) -> None:
        provider = _Provider()
        provider._info = provider.agent.__class__(
            provider="echo",
            display_name="E",
            description="d",
            models=(ModelInfo(id="plain", name="Plain"),),
        )
        client = await _connect(clients, await _host(provider))
        response = await client.request(
            CREATE_MODEL_RESPONSE_METHOD,
            params(new_model_response_uri(), model={"id": "plain"}),
        )
        assert response["error"]["code"] == -32602

    async def test_the_uri_is_taken(self, clients: list[Client]) -> None:
        client = await _connect(clients, await _host(_Provider(run=_forever)))
        channel = new_model_response_uri()
        assert (await client.request(CREATE_MODEL_RESPONSE_METHOD, params(channel)))["result"] == {}
        again = await client.request(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        assert again["error"]["code"] == -32010

    async def test_policy_denial_is_permission_denied(self, clients: list[Client]) -> None:
        class Denying(LoopbackSingleUserPolicy):
            def may_create_model_response(self, info: Any, params: Mapping[str, Any]) -> bool:
                return False

        client = await _connect(clients, await _host(policy=Denying()))
        response = await client.request(
            CREATE_MODEL_RESPONSE_METHOD, params(new_model_response_uri())
        )
        assert response["error"]["code"] == -32009

    async def test_the_provider_may_refuse_with_its_own_error(self, clients: list[Client]) -> None:
        class NeedsAuth(_Provider):
            async def validate_model_response(self, request: ModelResponseRequest) -> None:
                raise AhpError(-32007, "sign in")

        client = await _connect(clients, await _host(NeedsAuth()))
        channel = new_model_response_uri()
        created = await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        subscribed = await client.send("subscribe", {"channel": channel})
        assert (await client.answer(created))["error"]["code"] == -32007
        # A subscribe that was waiting on the command fails with its error.
        assert (await client.answer(subscribed))["error"]["code"] == -32007
        assert not client.host.sequencer.has_channel(channel)

    async def test_a_host_without_the_extension_answers_method_not_found(
        self, clients: list[Client]
    ) -> None:
        host = await _host(_NoModelResponses())
        client = await _connect(clients, host)
        response = await client.request(
            CREATE_MODEL_RESPONSE_METHOD, params(new_model_response_uri())
        )
        assert response["error"]["code"] == -32601

    async def test_a_provider_without_the_capability_advertises_nothing(self) -> None:
        wire = Host._agent_wire(_NoModelResponses())
        assert not any(supports_model_responses(m) for m in wire["models"])
        assert utility_model(wire) is not None  # the hint is the provider's to give


class TestPrivacyAndCancellation:
    async def test_another_connection_cannot_subscribe(self, clients: list[Client]) -> None:
        host = await _host(_Provider(run=_forever))
        owner = await _connect(clients, host, "owner")
        other = await _connect(clients, host, "other")
        channel = new_model_response_uri()
        assert (await owner.request(CREATE_MODEL_RESPONSE_METHOD, params(channel)))["result"] == {}
        refused = await other.request("subscribe", {"channel": channel})
        assert refused["error"]["code"] == -32009
        # The refusal does not release it, and an `unsubscribe` from the other
        # connection does not cancel it.
        await other.notify("unsubscribe", {"channel": channel})
        await other.request("ping", {})
        assert host._model_responses.knows(channel)
        assert (await owner.request("subscribe", {"channel": channel}))["result"]["snapshot"]

    async def test_unsubscribe_cancels_the_provider(self, clients: list[Client]) -> None:
        provider = _Provider(run=_forever)
        client = await _connect(clients, await _host(provider))
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.request("subscribe", {"channel": channel})
        await client.notify("unsubscribe", {"channel": channel})
        async with asyncio.timeout(5):
            await provider.cancelled.wait()
        assert not client.host.sequencer.has_channel(channel)

    async def test_unsubscribe_pipelined_behind_the_command_never_starts_the_call(
        self, clients: list[Client]
    ) -> None:
        started = asyncio.Event()

        async def run(request: ModelResponseRequest, sink: ModelResponseSink) -> None:
            started.set()

        host = await _host(_Provider(run=run))
        client = await _connect(clients, host)
        channel = new_model_response_uri()
        created = await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.notify("unsubscribe", {"channel": channel})
        assert (await client.answer(created))["result"] == {}
        await client.until(lambda: len(host._model_responses) == 0)
        await client.request("ping", {})
        assert not started.is_set()

    async def test_closing_the_connection_cancels_the_provider(self, clients: list[Client]) -> None:
        provider = _Provider(run=_forever)
        host = await _host(provider)
        client = await _connect(clients, host)
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.request("subscribe", {"channel": channel})
        await client.transport.close()
        async with asyncio.timeout(5):
            await provider.cancelled.wait()
        await client.until(lambda: len(host._model_responses) == 0)

    async def test_it_is_not_resumed_by_reconnect(self, clients: list[Client]) -> None:
        host = await _host(_Provider(run=_forever))
        client = await _connect(clients, host, "owner")
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.request("subscribe", {"channel": channel})
        again = Client(host)
        clients.append(again)
        result = (
            await again.request(
                "reconnect",
                {"clientId": "owner", "lastSeenServerSeq": 0, "subscriptions": [channel]},
            )
        )["result"]
        assert channel in result.get("missing", []) or not result.get("snapshots")


class TestProviderFailure:
    async def test_an_exception_fails_the_response_without_leaking(
        self, clients: list[Client]
    ) -> None:
        async def run(request: ModelResponseRequest, sink: ModelResponseSink) -> None:
            await sink.part({"kind": "markdown", "id": "t", "content": "partial"})
            raise RuntimeError("secret /private/path")

        client = await _connect(clients, await _host(_Provider(run=run)))
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.send("subscribe", {"channel": channel})
        state = await client.finished(channel)
        assert state["lifecycle"]["status"] == "failed"
        assert state["lifecycle"]["error"]["errorType"] == "providerError"
        assert state["parts"][0]["content"] == "partial"  # what streamed stays
        assert "secret" not in repr(client.actions)

    async def test_a_provider_that_returns_unfinished_fails(self, clients: list[Client]) -> None:
        async def run(request: ModelResponseRequest, sink: ModelResponseSink) -> None:
            return

        client = await _connect(clients, await _host(_Provider(run=run)))
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.send("subscribe", {"channel": channel})
        assert (await client.finished(channel))["lifecycle"]["status"] == "failed"

    async def test_a_call_to_a_tool_not_offered_fails_invalid_tool_call(
        self, clients: list[Client]
    ) -> None:
        async def run(request: ModelResponseRequest, sink: ModelResponseSink) -> None:
            call = {"toolCallId": "1", "toolName": "other", "input": {}}
            await sink.part({"kind": "toolCall", "toolCall": call})
            await sink.complete("toolCalls")

        client = await _connect(clients, await _host(_Provider(run=run)))
        channel = new_model_response_uri()
        await client.send(CREATE_MODEL_RESPONSE_METHOD, params(channel))
        await client.send("subscribe", {"channel": channel})
        state = await client.finished(channel)
        assert state["lifecycle"]["error"]["errorType"] == "invalidToolCall"
        assert state["parts"] == []


class TestDiscovery:
    async def test_echo_advertises_the_extension_and_a_hidden_utility_model(
        self, clients: list[Client]
    ) -> None:
        client = Client(await _host())
        clients.append(client)
        root = (await client.initialize())["snapshots"][0]["state"]
        agent = root["agents"][0]
        models = {m["id"]: m for m in agent["models"]}
        assert all(supports_model_responses(m) for m in models.values())
        assert not is_hidden(models["echo-1"])
        assert is_hidden(models["echo-utility"])
        assert utility_model(agent) == {"id": "echo-utility"}


async def _forever(request: ModelResponseRequest, sink: ModelResponseSink) -> None:
    await asyncio.Event().wait()
