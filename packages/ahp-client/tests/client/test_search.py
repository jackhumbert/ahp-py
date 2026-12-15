"""`create_search` against the real sibling host, over the in-memory transport.

The wire shape of the command is covered with a fake host in
`test_chats_and_tools.py`; this drives the whole loop: the capability, the
command, the subscription and the results the client's mirror reduces.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ahp_client.api import connect
from ahp_client.client.errors import AlreadyExists, InvalidParams

from ._sibling import requires_sibling_host


@pytest.fixture
async def client_and_root(tmp_path: Path) -> AsyncIterator[tuple[Any, Path]]:
    from ahp_host.core import Host, LoopbackSingleUserPolicy
    from ahp_host.core.resources import RootedFilesystemResourceProvider
    from ahp_host.provider import EchoProvider
    from ahp_protocol.transport import memory_pair

    root = tmp_path / "work"
    root.mkdir()
    (root / "notes.txt").write_text("first line\nthe needle is here\n")
    (root / "other.txt").write_text("nothing\n")
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(root),
    )
    client_side, host_side = memory_pair()
    served = asyncio.get_running_loop().create_task(host.serve(host_side))
    try:
        async with connect(transport=client_side) as client:
            yield client, root
    finally:
        served.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await served
        await host.aclose()


async def _open(client: Any, uri: str) -> None:
    """Subscribe the way the runtime does: bind the reducer, then apply the snapshot."""
    client.mirror.bind(uri, "search")
    result, _subscription = await client.protocol.subscribe(uri)
    client.mirror.apply_snapshot(result["snapshot"], reducer_name="search")


async def _completed(client: Any, uri: str) -> dict[str, Any]:
    async with asyncio.timeout(5):
        while True:
            state = client.mirror.state(uri)
            if isinstance(state, dict) and state["lifecycle"]["status"] in ("completed", "failed"):
                return dict(state)
            await asyncio.sleep(0.01)


@requires_sibling_host
async def test_create_search_streams_results_into_the_mirror(
    client_and_root: tuple[Any, Path],
) -> None:
    client, root = client_and_root
    query = {
        "text": "needle",
        "targets": [{"kind": "fileText", "roots": [root.as_uri()]}, {"kind": "sessions"}],
    }
    uri = "ahp-search:/client-e2e"
    assert await client.protocol.create_search(uri, query) == {}
    await _open(client, uri)
    final = await _completed(client, uri)
    assert final["lifecycle"] == {"status": "completed", "reason": "exhausted"}
    assert [(r["kind"], r["resource"], r["range"]["start"]["line"]) for r in final["results"]] == [
        ("fileText", (root / "notes.txt").as_uri(), 1)
    ]
    assert final["results"][0]["match"] == {
        "text": "the needle is here",
        "highlights": [{"rangeStart": 4, "rangeEnd": 10}],
    }


@requires_sibling_host
async def test_create_search_query_change_goes_through_the_client(
    client_and_root: tuple[Any, Path],
) -> None:
    client, root = client_and_root
    uri = "ahp-search:/client-change"
    target = {"kind": "fileText", "roots": [root.as_uri()]}
    await client.protocol.create_search(uri, {"text": "needle", "targets": [target]})
    await _open(client, uri)
    await _completed(client, uri)
    client.protocol.dispatch(
        uri, {"type": "search/queryChanged", "query": {"text": "nothing", "targets": [target]}}
    )
    async with asyncio.timeout(5):
        while True:
            state = client.mirror.state(uri)
            if (
                state["query"]["text"] == "nothing"
                and state["lifecycle"]["status"] == "completed"
                and state["results"]
            ):
                break
            await asyncio.sleep(0.01)
    assert [r["resource"] for r in client.mirror.state(uri)["results"]] == [
        (root / "other.txt").as_uri()
    ]


@requires_sibling_host
async def test_create_search_errors_reach_the_caller(client_and_root: tuple[Any, Path]) -> None:
    client, root = client_and_root
    target = {"kind": "fileText", "roots": [root.as_uri()]}
    with pytest.raises(InvalidParams):
        await client.protocol.create_search(
            "ahp-search:/bad", {"text": "(", "isRegex": True, "targets": [target]}
        )
    await client.protocol.create_search("ahp-search:/dup", {"text": "x", "targets": [target]})
    with pytest.raises(AlreadyExists):
        await client.protocol.create_search("ahp-search:/dup", {"text": "y", "targets": [target]})
