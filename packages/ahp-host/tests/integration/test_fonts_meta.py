"""The fonts a host declares under ``InitializeResult._meta["ahp-py/fonts"]``."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.ext.fonts import FONTS_META_KEY, declaration
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider

from .test_host_end_to_end import FakeClient

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


_DECLARATION = declaration(
    family="nasin nanpa",
    uri="file:///fonts/nasin-nanpa.otf",
    content_type="font/otf",
    size=178796,
    sha256="a" * 64,
    ranges=["U+F1900-U+F19BF"],
)


async def _initialize(host: Host) -> tuple[FakeClient, asyncio.Task[None], dict[str, Any]]:
    client_transport, server_transport = memory_pair()
    task = asyncio.create_task(host.serve(server_transport))
    client = FakeClient(client_transport)
    client.serve_task = task  # type: ignore[attr-defined]
    response = await client.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": "c-f",
            "protocolVersions": ["0.9.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    return client, task, response


async def _close(client: FakeClient, task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    del client


async def test_a_host_with_fonts_declares_them_to_its_clients() -> None:
    host = Host(EchoProvider(), LoopbackSingleUserPolicy(), fonts=[dict(_DECLARATION)])
    client, task, response = await _initialize(host)
    try:
        meta = response["result"]["_meta"]
        assert meta[FONTS_META_KEY] == [_DECLARATION]
    finally:
        await _close(client, task)
        await host.aclose()


async def test_a_host_without_fonts_leaves_the_key_out() -> None:
    host = Host(EchoProvider(), LoopbackSingleUserPolicy())
    client, task, response = await _initialize(host)
    try:
        assert FONTS_META_KEY not in response["result"]["_meta"]
    finally:
        await _close(client, task)
        await host.aclose()


async def test_an_empty_font_list_declares_nothing() -> None:
    host = Host(EchoProvider(), LoopbackSingleUserPolicy(), fonts=[])
    client, task, response = await _initialize(host)
    try:
        assert FONTS_META_KEY not in response["result"]["_meta"]
    finally:
        await _close(client, task)
        await host.aclose()


def test_a_malformed_declaration_is_refused_at_construction() -> None:
    broken = dict(_DECLARATION, contentType="font/woff2")
    with pytest.raises(ValueError, match="malformed font declaration"):
        Host(EchoProvider(), LoopbackSingleUserPolicy(), fonts=[broken])
