"""`ext-model-responses` client side: `create_model_response`, the model listing helpers.

The streaming tests run the client against the real sibling host (echo provider) over
the in-memory transport; the listing helpers are pure and always run.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from ahp_client.api import ModelResponseCancelled, ModelResponseFailed, connect
from ahp_client.api.model_responses import model_response_models, utility_model_of
from ahp_client.client.errors import InvalidParams, MethodNotFound, ProviderNotFound

from ._sibling import requires_sibling_host

USER = {"role": "user", "parts": [{"kind": "text", "text": "hello model world"}]}


def test_listing_skips_hidden_models_unless_asked() -> None:
    agents: list[dict[str, Any]] = [
        {
            "provider": "p",
            "models": [
                {"id": "a", "_meta": {"x-modelResponses": {}}},
                {"id": "b", "_meta": {"x-modelResponses": {}, "x-isHidden": True}},
                {"id": "c", "_meta": {"x-modelResponses": {}, "x-isHidden": False}},
                {"id": "d"},
            ],
            "_meta": {"x-utilityModel": {"id": "b"}},
        },
        {"provider": "q", "models": [{"id": "z", "_meta": {"x-modelResponses": {}}}]},
    ]
    assert [m["id"] for m in model_response_models(agents)] == ["a", "c", "z"]
    assert [m["id"] for m in model_response_models(agents, "p")] == ["a", "c"]
    assert [m["id"] for m in model_response_models(agents, "p", include_hidden=True)] == [
        "a",
        "b",
        "c",
    ]
    assert utility_model_of(agents, "p") == {"id": "b"}
    assert utility_model_of(agents, "q") is None
    assert utility_model_of(agents, "missing") is None


@pytest.fixture
async def client_and_provider() -> AsyncIterator[tuple[Any, Any]]:
    from ahp_host.core import Host, LoopbackSingleUserPolicy
    from ahp_host.provider import EchoProvider
    from ahp_protocol.transport import memory_pair

    class Provider(EchoProvider):
        mode = "echo"
        cancelled: asyncio.Event

        async def run_model_response(self, request: Any, sink: Any) -> None:
            if self.mode == "hang":
                await sink.part({"kind": "markdown", "id": "t", "content": "so far"})
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled.set()
                    raise
            if self.mode == "fail":
                await sink.part({"kind": "markdown", "id": "t", "content": "partial"})
                raise RuntimeError("boom")
            await super().run_model_response(request, sink)

    provider = Provider()
    provider.cancelled = asyncio.Event()
    host = Host(provider=provider, policy=LoopbackSingleUserPolicy())
    client_side, host_side = memory_pair()
    served = asyncio.get_running_loop().create_task(host.serve(host_side))
    try:
        async with connect(transport=client_side) as client:
            yield client, provider
    finally:
        served.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await served


def _provider(client: Any) -> str:
    return str(client.agents()[0]["provider"])


@requires_sibling_host
async def test_streams_states_and_ends_completed(client_and_provider: tuple[Any, Any]) -> None:
    client, _ = client_and_provider
    response = await client.create_model_response(
        provider=_provider(client), model="echo-1", messages=[USER]
    )
    states = [state async for state in response]
    assert states[-1]["lifecycle"]["status"] == "completed"
    assert states[-1]["parts"][0]["content"] == "hello model world"
    assert (await response.result()) == states[-1]
    # The channel is released once it ends: nothing left in the mirror.
    assert response.uri not in client.mirror.channels


@requires_sibling_host
async def test_result_alone_is_the_completed_state(client_and_provider: tuple[Any, Any]) -> None:
    client, _ = client_and_provider
    response = await client.create_model_response(
        provider=_provider(client),
        model={"id": "echo-1"},
        messages=[USER],
        max_output_tokens=2,
    )
    final = await response.result()
    assert final["lifecycle"]["reason"] == "maxOutputTokens"
    assert final["parts"][0]["content"] == "hello model"


@requires_sibling_host
async def test_a_failed_response_raises_with_the_error_info(
    client_and_provider: tuple[Any, Any],
) -> None:
    client, provider = client_and_provider
    provider.mode = "fail"
    response = await client.create_model_response(
        provider=_provider(client), model="echo-1", messages=[USER]
    )
    with pytest.raises(ModelResponseFailed) as caught:
        await response.result()
    assert caught.value.error["errorType"] == "providerError"
    assert caught.value.state["parts"][0]["content"] == "partial"


@requires_sibling_host
async def test_leaving_early_unsubscribes_and_the_host_cancels(
    client_and_provider: tuple[Any, Any],
) -> None:
    client, provider = client_and_provider
    provider.mode = "hang"
    async with await client.create_model_response(
        provider=_provider(client), model="echo-1", messages=[USER]
    ) as response:
        async for state in response:
            if state["parts"]:
                break
    async with asyncio.timeout(5):
        await provider.cancelled.wait()
    with pytest.raises(ModelResponseCancelled):
        await response.result()


@requires_sibling_host
async def test_cancelling_result_unsubscribes(client_and_provider: tuple[Any, Any]) -> None:
    client, provider = client_and_provider
    provider.mode = "hang"
    response = await client.create_model_response(
        provider=_provider(client), model="echo-1", messages=[USER]
    )
    waiting = asyncio.create_task(response.result())
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    async with asyncio.timeout(5):
        await provider.cancelled.wait()


@requires_sibling_host
async def test_direct_errors_raise_from_create(client_and_provider: tuple[Any, Any]) -> None:
    client, _ = client_and_provider
    with pytest.raises(ProviderNotFound):
        await client.create_model_response(provider="nope", model="echo-1", messages=[USER])
    with pytest.raises(InvalidParams):
        await client.create_model_response(provider=_provider(client), model="echo-1", messages=[])
    # A refused response leaves nothing bound.
    assert not [u for u in client.mirror.channels if u.startswith("x-model-response:")]


@requires_sibling_host
async def test_a_host_without_the_extension_is_method_not_found() -> None:
    from ahp_host.core import Host, LoopbackSingleUserPolicy
    from ahp_host.provider import EchoProvider
    from ahp_protocol.transport import memory_pair

    class Plain(EchoProvider):
        run_model_response = None  # type: ignore[assignment]

    host = Host(provider=Plain(), policy=LoopbackSingleUserPolicy())
    client_side, host_side = memory_pair()
    served = asyncio.get_running_loop().create_task(host.serve(host_side))
    try:
        async with connect(transport=client_side) as client:
            with pytest.raises(MethodNotFound):
                await client.create_model_response(
                    provider=_provider(client), model="echo-1", messages=[USER]
                )
    finally:
        served.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await served


@requires_sibling_host
async def test_the_client_lists_models_and_the_utility_model(
    client_and_provider: tuple[Any, Any],
) -> None:
    client, _ = client_and_provider
    ids = {m["id"] for m in client.model_response_models()}
    assert "echo-1" in ids
    assert "echo-utility" not in ids
    hidden = {m["id"] for m in client.model_response_models(include_hidden=True)}
    assert "echo-utility" in hidden
    assert client.utility_model(_provider(client)) == {"id": "echo-utility"}
