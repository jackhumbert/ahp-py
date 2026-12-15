"""`create_session(meta=)` and `open_session(meta=)` put the mapping on the request's `_meta`."""

from __future__ import annotations

import asyncio
from typing import Any

from ahp_protocol.ext.delegation import delegation_origin
from ahp_protocol.transport import memory_pair

from ahp_client import connect
from ahp_client.testing import echo_host

from ._sibling import requires_sibling_host


def _sent(host: object, method: str) -> list[dict[str, object]]:
    return [m["params"] for m in host.received if m.get("method") == method]  # type: ignore[attr-defined]


@requires_sibling_host
async def test_create_session_sends_its_meta_and_origin_wins_a_clash() -> None:
    from ahp_host.core import Host, LoopbackSingleUserPolicy
    from ahp_host.provider import AgentSessionContext, EchoProvider

    class Capturing(EchoProvider):
        metas: list[Any] = []  # noqa: RUF012

        async def create_session(self, context: AgentSessionContext) -> Any:
            self.metas.append(context.meta)
            return await super().create_session(context)

    provider = Capturing()
    host = Host(provider, LoopbackSingleUserPolicy())
    client_side, host_side = memory_pair()
    serving = asyncio.get_running_loop().create_task(host.serve(host_side))
    try:
        async with connect(transport=client_side) as client:
            name = str(client.agents()[0]["provider"])
            await client.create_session(provider=name, cwd=".", meta={"tenant": "acme"})
            await client.create_session(
                provider=name,
                cwd=".",
                meta={"tenant": "acme", "ahp-py/origin": "spoofed"},
                origin=delegation_origin("ahp-session:/s", "ahp-chat:/c", "call-1"),
            )
            await client.create_session(provider=name, cwd=".")
    finally:
        await host.aclose()
        serving.cancel()
    plain, both, none = provider.metas
    assert plain == {"tenant": "acme"}
    assert both["tenant"] == "acme"
    assert both["ahp-py/origin"] != "spoofed"
    assert none is None


async def test_open_session_sends_its_meta_on_the_subscribe() -> None:
    host = echo_host()
    await host.start()
    try:
        async with connect(transport=host.transport()) as client:
            await client.open_session("ahp-session:/other", meta={"tenant": "acme"})
            await client.open_session("ahp-session:/third")
    finally:
        await host.stop()
    subscribes = [
        p for p in _sent(host, "subscribe") if str(p["channel"]).startswith("ahp-session:/")
    ]
    with_meta = next(p for p in subscribes if p["channel"] == "ahp-session:/other")
    without = next(p for p in subscribes if p["channel"] == "ahp-session:/third")
    assert with_meta["_meta"] == {"tenant": "acme"}
    assert "_meta" not in without
