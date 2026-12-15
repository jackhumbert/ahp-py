"""Answering a host's relayed agent extension requests (`ahp-py/clientExtension`)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    CLIENT_EXTENSIONS_CAPABILITY,
    request_params,
)
from ahp_protocol.ext.redaction import REDACTION_CAPABILITY
from ahp_protocol.transport import memory_pair

from ahp_client import connect
from ahp_client.client import ClientConfig
from ahp_client.client.errors import InvalidParams, MethodNotFound, PermissionDenied, RpcError
from ahp_client.serve import ClientExtensionRequest, ClientExtensions
from ahp_client.serve.extensions import EXTENSION_FAILED
from ahp_client.testing import FakeRpcError, echo_host

from ._sibling import requires_sibling_host

SESSION = "ahp-session:/s1"


async def _acme(request: ClientExtensionRequest) -> Any:
    return {"method": request.method, "session": request.session, "params": dict(request.params)}


async def _deeper(request: ClientExtensionRequest) -> Any:
    return "deeper"


async def _refuse(request: ClientExtensionRequest) -> Any:
    raise PermissionDenied(-32009, "not allowed")


async def test_the_longest_prefix_answers() -> None:
    extensions = ClientExtensions({"_acme/": _acme, "_acme/deep/": _deeper})
    assert extensions.prefixes == ("_acme/", "_acme/deep/")
    shallow = await extensions.handle(request_params(SESSION, "_acme/ask", {"q": 1}))
    assert shallow == {"method": "_acme/ask", "session": SESSION, "params": {"q": 1}}
    assert await extensions.handle(request_params(SESSION, "_acme/deep/x", {})) == "deeper"


async def test_a_method_nobody_answers_is_method_not_found() -> None:
    extensions = ClientExtensions({"_acme/": _acme})
    with pytest.raises(MethodNotFound):
        await extensions.handle(request_params(SESSION, "_other/x", {}))


async def test_malformed_params_are_invalid_params() -> None:
    with pytest.raises(InvalidParams):
        await ClientExtensions({"_acme/": _acme}).handle({"method": "_acme/x"})


def test_a_prefix_outside_the_extension_namespace_is_refused() -> None:
    for bad in ("acme/", "", "_"):
        with pytest.raises(ValueError, match="must start with"):
            ClientExtensions().register(bad, _acme)


def test_the_decorator_registers_and_unregister_removes() -> None:
    extensions = ClientExtensions()
    extensions.on("_acme/")(_acme)
    assert list(extensions.prefixes) == ["_acme/"]
    extensions.unregister("_acme/")
    assert list(extensions.prefixes) == []


def test_the_handshake_meta_carries_every_opt_in() -> None:
    assert ClientConfig().meta() is None
    config = ClientConfig(redaction=True, ext_prefixes=("_acme/",))
    assert config.meta() == {
        REDACTION_CAPABILITY: {},
        CLIENT_EXTENSIONS_CAPABILITY: {"prefixes": ["_acme/"]},
    }


async def test_connect_advertises_the_prefixes_and_answers_the_host() -> None:
    host = echo_host()
    await host.start()
    try:
        async with connect(
            transport=host.transport(), redaction=True, extensions={"_acme/": _acme}
        ):
            [initialize] = [m for m in host.received if m.get("method") == "initialize"]
            assert initialize["params"]["_meta"] == {
                REDACTION_CAPABILITY: {},
                CLIENT_EXTENSIONS_CAPABILITY: {"prefixes": ["_acme/"]},
            }
            result = await asyncio.wait_for(
                host.call(CLIENT_EXTENSION_METHOD, request_params(SESSION, "_acme/ask", {"q": 2})),
                2,
            )
            assert result == {"method": "_acme/ask", "session": SESSION, "params": {"q": 2}}
            with pytest.raises(FakeRpcError) as unmatched:
                await asyncio.wait_for(
                    host.call(CLIENT_EXTENSION_METHOD, request_params(SESSION, "_zzz/ask", {})), 2
                )
            assert unmatched.value.error["code"] == -32601
    finally:
        await host.stop()


async def test_a_handlers_rpc_error_keeps_its_code_and_message() -> None:
    host = echo_host()
    await host.start()
    try:
        async with connect(transport=host.transport(), extensions={"_acme/": _refuse}):
            with pytest.raises(FakeRpcError) as refused:
                await asyncio.wait_for(
                    host.call(CLIENT_EXTENSION_METHOD, request_params(SESSION, "_acme/ask", {})), 2
                )
    finally:
        await host.stop()
    assert refused.value.error["code"] == -32009
    assert refused.value.error["message"] == "not allowed"
    assert issubclass(PermissionDenied, RpcError)


async def test_without_extensions_nothing_is_advertised_and_the_relay_is_refused() -> None:
    host = echo_host()
    await host.start()
    try:
        async with connect(transport=host.transport()):
            [initialize] = [m for m in host.received if m.get("method") == "initialize"]
            assert "_meta" not in initialize["params"]
            with pytest.raises(FakeRpcError) as refused:
                await asyncio.wait_for(
                    host.call(CLIENT_EXTENSION_METHOD, request_params(SESSION, "_acme/ask", {})), 2
                )
    finally:
        await host.stop()
    assert refused.value.error["code"] == -32601


@requires_sibling_host
async def test_the_sibling_host_relays_an_agents_request_to_this_client() -> None:
    from ahp_host.core import Host, LoopbackSingleUserPolicy
    from ahp_host.provider import AgentSessionContext, EchoProvider
    from ahp_host.provider.base import NoRelayClientError, RelaysToClients

    class Capturing(EchoProvider):
        publishers: dict[str, Any] = {}  # noqa: RUF012

        async def create_session(self, context: AgentSessionContext) -> Any:
            self.publishers[context.session_uri] = context.publisher
            return await super().create_session(context)

    provider = Capturing()
    host = Host(provider, LoopbackSingleUserPolicy())
    served: list[asyncio.Task[Any]] = []

    def attach() -> Any:
        client_side, host_side = memory_pair()
        served.append(asyncio.get_running_loop().create_task(host.serve(host_side)))
        return client_side

    try:
        async with (
            connect(transport=attach(), extensions={"_acme/": _acme}) as answering,
            connect(transport=attach()) as stock,
        ):
            session = await answering.create_session(
                provider=str(answering.agents()[0]["provider"]), cwd="."
            )
            publisher = provider.publishers[session.uri]
            assert isinstance(publisher, RelaysToClients)
            got = await asyncio.wait_for(publisher.relay_to_client("_acme/ask", {"q": 3}), 5)
            assert got == {"method": "_acme/ask", "session": session.uri, "params": {"q": 3}}
            # A method outside the advertised prefixes is never sent to it.
            with pytest.raises(NoRelayClientError):
                await publisher.relay_to_client("_other/ask", {})
            await stock.open_session(session.uri)
    finally:
        await host.aclose()


async def test_an_unexpected_exception_is_answered_generically() -> None:
    async def boom(request: ClientExtensionRequest) -> Any:
        raise RuntimeError("secret /home/me/token")

    extensions = ClientExtensions({"_acme/": boom})
    with pytest.raises(RpcError) as raised:
        await extensions.handle(request_params(SESSION, "_acme/ask", {}))
    assert raised.value.code == -32603
    assert raised.value.message == EXTENSION_FAILED
    assert "secret" not in str(raised.value)
