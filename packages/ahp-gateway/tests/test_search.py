"""The gateway's search channel: one search on the surface, one per node behind it.

Nodes are real `ahp-host` hosts over memory pairs (see `tests.fleet`), each
serving a directory of its own, and the surface is a raw `AhpClient`: what a
test reads is what a stock client receives.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from ahp_client import AhpClient, RpcError
from ahp_client.client.events import ActionEvent
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.core.resources import ResourceContent, RootedFilesystemResourceProvider
from ahp_host.core.search import SearchLimits
from ahp_host.provider.echo import EchoProvider
from ahp_protocol.reducers import REDUCERS

from ahp_gateway.core.search import advertised_targets
from ahp_gateway.core.uris import qualify_file_uris
from ahp_gateway.registry import NodeRecord
from tests.fleet import DEV, Fleet, everyone_is_a_dev
from tests.flowfleet import eventually
from tests.test_run_isolation import (  # noqa: F401 - the fixture itself
    OTHER,
    OWNER,
    run,
)

pytestmark = pytest.mark.anyio

INVALID_PARAMS = -32602
PERMISSION_DENIED = -32009
ALREADY_EXISTS = -32010


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Gated(RootedFilesystemResourceProvider):
    """Reads wait for the test, so a search on this node stays `running`."""

    gate: asyncio.Event

    async def read(self, uri: str) -> ResourceContent:
        await self.gate.wait()
        return await super().read(uri)


def _host(root: Path | None, *, limits: SearchLimits | None = None, resources: Any = None) -> Host:
    provider = resources
    if provider is None and root is not None:
        provider = RootedFilesystemResourceProvider(root)
    kwargs: dict[str, Any] = {"search_limits": limits}
    if provider is not None:
        kwargs["resources"] = provider
        kwargs["default_directory"] = root.as_uri() if root is not None else None
    return Host(EchoProvider(provider_id="echo"), LoopbackSingleUserPolicy(), **kwargs)


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "src").mkdir(parents=True)
    b.mkdir()
    (a / "src" / "x.txt").write_text("hello parse\nnothing\nparse again\n")
    (b / "y.txt").write_text("another parse\nparse and parse\n")
    return a, b


def _fleet(hosts: Mapping[str, Host], **options: Any) -> Fleet:
    # A node that comes back bounces the surface; none should within a test.
    options.setdefault("redial_backoff", (30.0, 30.0))
    return Fleet(
        dict(hosts),
        [NodeRecord(node_id, f"mem://{node_id}", DEV) for node_id in hosts],
        everyone_is_a_dev,
        **options,
    )


def _two(tmp_path: Path, **options: Any) -> tuple[Fleet, Path, Path]:
    a, b = _tree(tmp_path)
    return _fleet({"node-a": _host(a), "node-b": _host(b)}, **options), a, b


async def _connect(fleet: Fleet, client_id: str = "surface-1") -> tuple[AhpClient, dict[str, Any]]:
    raw = AhpClient(fleet.surface_transport())
    await raw.connect()
    return raw, await raw.initialize(client_id=client_id)


def _query(text: str, *targets: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    return {"text": text, "targets": [dict(t) for t in targets], **extra}


def _files(*roots: str, kind: str = "fileText") -> dict[str, Any]:
    return {"kind": kind, "roots": list(roots)}


class Watch:
    """A search the surface created and subscribed to, mirrored the way a client does."""

    def __init__(self, raw: AhpClient, channel: str) -> None:
        self.raw, self.channel = raw, channel
        self.state: dict[str, Any] = {}
        self.actions: list[dict[str, Any]] = []
        self.envelopes: list[dict[str, Any]] = []
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @classmethod
    async def start(cls, raw: AhpClient, channel: str, query: Mapping[str, Any]) -> Watch:
        watch = cls(raw, channel)
        events = raw.events()
        await raw.request("createSearch", {"channel": channel, "query": dict(query)})
        result = await raw.request("subscribe", {"channel": channel})
        watch._begin(result, events)
        return watch

    @classmethod
    async def pipelined(cls, raw: AhpClient, channel: str, query: Mapping[str, Any]) -> Watch:
        """`createSearch` and `subscribe` sent back to back, before either is answered."""
        watch = cls(raw, channel)
        events = raw.events()
        _, result = await asyncio.gather(
            raw.request("createSearch", {"channel": channel, "query": dict(query)}),
            raw.request("subscribe", {"channel": channel}),
        )
        watch._begin(result, events)
        return watch

    def _begin(self, result: Mapping[str, Any], events: Any) -> None:
        snapshot = result["snapshot"]
        self.state = snapshot["state"]
        self.from_seq = snapshot["fromSeq"]
        self._task = asyncio.create_task(self._pump(events))

    async def _pump(self, events: Any) -> None:
        async for tagged in events:
            event = tagged.event
            if (
                isinstance(event, ActionEvent)
                and event.channel == self.channel
                and event.server_seq > self.from_seq
            ):
                self.from_seq = event.server_seq
                self.envelopes.append(event.envelope)
                self.actions.append(event.action)
                if "rejectionReason" not in event.envelope:
                    self.state = REDUCERS["search"](self.state, event.action)
                self._changed.set()

    async def until(self, ready: Callable[[], bool], timeout: float = 5.0) -> None:
        async with asyncio.timeout(timeout):
            while not ready():
                self._changed.clear()
                if ready():
                    return
                await self._changed.wait()

    @property
    def status(self) -> str:
        return str(self.state["lifecycle"]["status"])

    async def finished(self) -> dict[str, Any]:
        await self.until(lambda: self.status in ("completed", "failed"))
        return self.state

    @property
    def resources(self) -> list[str]:
        return sorted(r["resource"] for r in self.state["results"])

    def change(self, query: Mapping[str, Any]) -> None:
        self.raw.dispatch(self.channel, {"type": "search/queryChanged", "query": dict(query)})

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


@contextlib.asynccontextmanager
async def watching(
    fleet: Fleet, channel: str, query: Mapping[str, Any], client_id: str = "surface-1"
) -> AsyncIterator[Watch]:
    raw, _ = await _connect(fleet, client_id)
    watch = await Watch.start(raw, channel, query)
    try:
        yield watch
    finally:
        await watch.close()
        await raw.shutdown()


async def _refused(raw: AhpClient, channel: str, query: Mapping[str, Any]) -> RpcError:
    with pytest.raises(RpcError) as caught:
        await raw.request("createSearch", {"channel": channel, "query": dict(query)})
    return caught.value


# ─── the capability ──────────────────────────────────────────────────────────


def test_the_capability_is_the_union_of_what_the_nodes_offer() -> None:
    files = {"search": {"targets": ["fileNames", "fileText", "sessions"]}}
    chats = {"search": {"targets": ["chatMessages", "sessions", "somethingNew"]}}
    assert advertised_targets([files, chats]) == [
        "fileNames",
        "fileText",
        "sessions",
        "chatMessages",
    ]
    assert advertised_targets([chats]) == ["sessions", "chatMessages"]


def test_no_node_that_searches_means_no_capability() -> None:
    assert advertised_targets([{}, {"search": {}}, {"search": {"targets": "all"}}]) is None
    assert advertised_targets([]) is None


async def test_the_initialize_result_offers_each_kind_some_node_can_serve(tmp_path: Path) -> None:
    a, _ = _tree(tmp_path)
    mixed = _fleet({"node-a": _host(a), "node-b": _host(None)})
    bare = _fleet({"node-a": _host(None), "node-b": _host(None)})
    try:
        _, init = await _connect(mixed)
        # Only node-a serves a directory, and that is enough for the file kinds.
        assert init["search"] == {"targets": ["fileNames", "fileText", "sessions", "chatMessages"]}
        _, init = await _connect(bare)
        assert init["search"] == {"targets": ["sessions", "chatMessages"]}
    finally:
        await mixed.aclose()
        await bare.aclose()


async def test_a_kind_no_node_offers_is_refused(tmp_path: Path) -> None:
    fleet = _fleet({"node-a": _host(None), "node-b": _host(None)})
    try:
        raw, _ = await _connect(fleet)
        error = await _refused(raw, "ahp-search:/s1", _query("x", _files("ahp-file:///node-a")))
        assert error.code == INVALID_PARAMS
    finally:
        await fleet.aclose()


# ─── files ───────────────────────────────────────────────────────────────────


async def test_file_text_over_two_nodes_comes_back_in_the_surfaces_spelling(
    tmp_path: Path,
) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            state = await watch.finished()
            assert state["lifecycle"] == {"status": "completed", "reason": "exhausted"}
            # One result per matching line, from both machines, as `ahp-file` URIs.
            assert watch.resources == [
                "ahp-file:///node-a/src/x.txt",
                "ahp-file:///node-a/src/x.txt",
                "ahp-file:///node-b/y.txt",
                "ahp-file:///node-b/y.txt",
            ]
            assert all(r["kind"] == "fileText" for r in state["results"])
    finally:
        await fleet.aclose()


async def test_a_root_may_be_spelled_the_way_vs_code_browses_it(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("another", _files("file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            await watch.finished()
            assert watch.resources == ["ahp-file:///node-b/y.txt"]
            # The query is held as the surface spelled it.
            assert watch.state["query"] == query
    finally:
        await fleet.aclose()


async def test_file_names_search_a_node_by_its_own_roots(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query(
            "x.txt", _files("ahp-file:///node-a", "ahp-file:///node-b", kind="fileNames")
        )
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            await watch.finished()
            assert watch.resources == ["ahp-file:///node-a/src/x.txt"]
            assert watch.state["results"][0]["kind"] == "fileName"
    finally:
        await fleet.aclose()


@pytest.mark.parametrize("flat", [False, True])
async def test_flat_places_on_and_off(tmp_path: Path, flat: bool) -> None:
    fleet, a, b = _two(tmp_path, flat_places=flat)
    try:
        if flat:
            # `ahp-file:///<node>: <root>/...`, the spelling the gateway itself lists.
            roots = [
                str(qualify_file_uris(path.resolve().as_uri(), node_id, None, flat=True))
                for path, node_id in ((a, "node-a"), (b, "node-b"))
            ]
            expected = sorted(
                str(qualify_file_uris(path.resolve().as_uri(), node_id, None, flat=True))
                for path, node_id in (
                    (a / "src" / "x.txt", "node-a"),
                    (a / "src" / "x.txt", "node-a"),
                    (b / "y.txt", "node-b"),
                    (b / "y.txt", "node-b"),
                )
            )
            assert all(": " in unquote(uri) for uri in expected)
        else:
            roots = ["ahp-file:///node-a", "ahp-file:///node-b"]
            expected = [
                "ahp-file:///node-a/src/x.txt",
                "ahp-file:///node-a/src/x.txt",
                "ahp-file:///node-b/y.txt",
                "ahp-file:///node-b/y.txt",
            ]
        async with watching(fleet, "ahp-search:/s1", _query("parse", _files(*roots))) as watch:
            await watch.finished()
            assert watch.resources == expected
    finally:
        await fleet.aclose()


async def test_only_target_uris_are_read_as_the_file_alias(tmp_path: Path) -> None:
    fleet, a, _ = _two(tmp_path)
    try:
        (a / "notes.txt").write_text("see file:///node-a/src for the rest\n")
        # The root uses VS Code's `file:///<node>` spelling; the text looks like one too
        # and must reach the node as typed.
        query = _query("file:///node-a/src", _files("file:///node-a"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            await watch.finished()
            assert watch.resources == ["ahp-file:///node-a/notes.txt"]
    finally:
        await fleet.aclose()


async def test_a_root_naming_no_node_the_connection_has_is_invalid(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        raw, _ = await _connect(fleet)
        for root in ("ahp-file:///typo", "ahp-file:///", "ahp-file://typo/x", "mem:///elsewhere"):
            error = await _refused(raw, "ahp-search:/s1", _query("x", _files(root)))
            assert error.code == INVALID_PARAMS, root
        # None of it was kept: the channel is still free.
        await raw.request(
            "createSearch",
            {"channel": "ahp-search:/s1", "query": _query("x", _files("ahp-file:///node-a"))},
        )
    finally:
        await fleet.aclose()


# ─── channels, ownership, limits ─────────────────────────────────────────────


async def test_a_pipelined_subscribe_waits_for_its_search(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        raw, _ = await _connect(fleet)
        watch = await Watch.pipelined(
            raw, "ahp-search:/s1", _query("another", _files("ahp-file:///node-b"))
        )
        await watch.finished()
        assert watch.resources == ["ahp-file:///node-b/y.txt"]
        await watch.close()
    finally:
        await fleet.aclose()


async def test_a_pipelined_subscribe_to_a_refused_search_fails_the_same_way(
    tmp_path: Path,
) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        raw, _ = await _connect(fleet)
        outcomes = await asyncio.gather(
            raw.request(
                "createSearch",
                {"channel": "ahp-search:/s1", "query": _query("x", _files("ahp-file:///nope"))},
            ),
            raw.request("subscribe", {"channel": "ahp-search:/s1"}),
            return_exceptions=True,
        )
        assert [o.code for o in outcomes if isinstance(o, RpcError)] == [INVALID_PARAMS] * 2
    finally:
        await fleet.aclose()


async def test_a_channel_in_use_is_already_exists_and_is_not_replaced(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("another", _files("ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            error = await _refused(watch.raw, "ahp-search:/s1", _query("zzz", *query["targets"]))
            assert error.code == ALREADY_EXISTS
            await watch.finished()
            assert watch.state["query"]["text"] == "another"
    finally:
        await fleet.aclose()


async def test_a_search_belongs_to_the_surface_that_created_it(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("another", _files("ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query, "surface-1"):
            stranger, _ = await _connect(fleet, "surface-2")
            answer = await stranger.request("subscribe", {"channel": "ahp-search:/s1"})
            assert "snapshot" not in answer
            # Its own namespace: the same URI is free on the other connection.
            await stranger.request("createSearch", {"channel": "ahp-search:/s1", "query": query})
    finally:
        await fleet.aclose()


async def test_the_per_connection_limit_is_a_clear_error_not_a_silent_drop(
    tmp_path: Path,
) -> None:
    fleet, _, _ = _two(tmp_path, max_searches=1)
    try:
        query = _query("another", _files("ahp-file:///node-b"))
        raw, _ = await _connect(fleet)
        await raw.request("createSearch", {"channel": "ahp-search:/s1", "query": query})
        error = await _refused(raw, "ahp-search:/s2", query)
        assert error.code == PERMISSION_DENIED
        assert "1 per connection" in error.message
        # Releasing one frees the slot.
        await raw.request("subscribe", {"channel": "ahp-search:/s1"})
        raw.notify("unsubscribe", {"channel": "ahp-search:/s1"})
        await eventually(lambda: len(fleet.hosts["node-b"]._searches) == 0)
        await raw.request("createSearch", {"channel": "ahp-search:/s2", "query": query})
    finally:
        await fleet.aclose()


async def test_a_surface_going_away_releases_its_searches_on_the_nodes(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        raw, _ = await _connect(fleet)
        await raw.request(
            "createSearch",
            {
                "channel": "ahp-search:/s1",
                "query": _query("another", _files("ahp-file:///node-b")),
            },
        )
        assert len(fleet.hosts["node-b"]._searches) == 1
        await raw.shutdown()
        # The surface going away takes its node links, and so the node searches, with it.
        await eventually(lambda: len(fleet.hosts["node-b"]._searches) == 0, timeout=10)
    finally:
        await fleet.aclose()


async def test_unsubscribe_closes_the_node_searches(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            await watch.finished()
            assert len(fleet.hosts["node-a"]._searches) == 1
            assert len(fleet.hosts["node-b"]._searches) == 1
            watch.raw.notify("unsubscribe", {"channel": "ahp-search:/s1"})
            await eventually(
                lambda: (
                    len(fleet.hosts["node-a"]._searches) == 0
                    and len(fleet.hosts["node-b"]._searches) == 0
                )
            )
            # The URI is free again.
            await watch.raw.request(
                "createSearch", {"channel": "ahp-search:/s1", "query": dict(query)}
            )
    finally:
        await fleet.aclose()


# ─── results and the lifecycle ───────────────────────────────────────────────


async def test_max_results_holds_across_the_nodes(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"), maxResults=4)
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            state = await watch.finished()
            assert len(state["results"]) == 4
            assert state["lifecycle"]["status"] == "completed"
            assert state["lifecycle"]["reason"] == "limitReached"
            # Each side had more than its share, so the cap is the gateway's.
            await eventually(
                lambda: (
                    len(fleet.hosts["node-a"]._searches) == 0
                    and len(fleet.hosts["node-b"]._searches) == 0
                )
            )
    finally:
        await fleet.aclose()


async def test_no_results_batch_is_ever_empty_unless_it_replaces(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            await watch.finished()
            for action in watch.actions:
                if action["type"] == "search/resultsChanged" and not action.get("replace"):
                    assert action["results"]
    finally:
        await fleet.aclose()


async def test_a_node_that_refuses_costs_only_its_own_results(tmp_path: Path) -> None:
    a, b = _tree(tmp_path)
    refusing = SearchLimits(max_per_connection=0)
    fleet = _fleet({"node-a": _host(a), "node-b": _host(b, limits=refusing)})
    try:
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            state = await watch.finished()
            assert state["lifecycle"]["status"] == "completed"
            assert state["lifecycle"]["_meta"] == {"ahp-gateway/failedNodes": ["node-b"]}
            assert set(watch.resources) == {"ahp-file:///node-a/src/x.txt"}
    finally:
        await fleet.aclose()


async def test_every_node_refusing_fails_the_command_with_the_first_error(
    tmp_path: Path,
) -> None:
    a, b = _tree(tmp_path)
    refusing = SearchLimits(max_per_connection=0)
    fleet = _fleet({"node-a": _host(a, limits=refusing), "node-b": _host(b, limits=refusing)})
    try:
        raw, _ = await _connect(fleet)
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"))
        error = await _refused(raw, "ahp-search:/s1", query)
        assert error.code == PERMISSION_DENIED
    finally:
        await fleet.aclose()


async def test_a_node_that_disconnects_mid_search_counts_as_failed(tmp_path: Path) -> None:
    a, b = _tree(tmp_path)
    gated = _Gated(b)
    gated.gate = asyncio.Event()
    fleet = _fleet({"node-a": _host(a), "node-b": _host(b, resources=gated)})
    try:
        query = _query("parse", _files("ahp-file:///node-a", "ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            # node-a is done; node-b is held at its first read.
            await watch.until(lambda: len(watch.state["results"]) == 2)
            await asyncio.sleep(0.1)
            assert watch.status == "running"
            await fleet.connector.sever("node-b")
            state = await watch.finished()
            assert state["lifecycle"]["status"] == "completed"
            assert state["lifecycle"]["_meta"] == {"ahp-gateway/failedNodes": ["node-b"]}
            assert set(watch.resources) == {"ahp-file:///node-a/src/x.txt"}
    finally:
        await fleet.aclose()


async def test_the_search_fails_when_every_node_that_had_work_failed(tmp_path: Path) -> None:
    a, b = _tree(tmp_path)
    gated = _Gated(b)
    gated.gate = asyncio.Event()
    fleet = _fleet({"node-a": _host(a), "node-b": _host(b, resources=gated)})
    try:
        query = _query("parse", _files("ahp-file:///node-b"))
        async with watching(fleet, "ahp-search:/s1", query) as watch:
            await asyncio.sleep(0.1)
            assert watch.status == "running"
            await fleet.connector.sever("node-b")
            state = await watch.finished()
            assert state["lifecycle"]["status"] == "failed"
            assert "node-b" in state["lifecycle"]["error"]["message"]
    finally:
        await fleet.aclose()


# ─── changing the query ──────────────────────────────────────────────────────


async def test_a_query_change_replaces_the_results_before_anything_else(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        roots = _files("ahp-file:///node-a", "ahp-file:///node-b")
        async with watching(fleet, "ahp-search:/s1", _query("parse", roots)) as watch:
            await watch.finished()
            before = len(watch.actions)
            watch.change(_query("another", roots))
            await watch.until(lambda: len(watch.actions) > before)
            await watch.until(
                lambda: watch.status == "completed" and len(watch.actions) > before + 2
            )
            fresh = watch.actions[before:]
            # The echo, with its origin; then the replacement, before any other search action.
            assert fresh[0]["type"] == "search/queryChanged"
            assert watch.envelopes[before]["origin"]["clientId"] == "surface-1"
            assert fresh[1] == {"type": "search/resultsChanged", "results": [], "replace": True}
            assert watch.resources == ["ahp-file:///node-b/y.txt"]
            assert watch.state["query"]["text"] == "another"
    finally:
        await fleet.aclose()


async def test_a_query_change_closes_the_nodes_that_drop_out_and_opens_those_that_join(
    tmp_path: Path,
) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        only_a = _query("parse", _files("ahp-file:///node-a"))
        async with watching(fleet, "ahp-search:/s1", only_a) as watch:
            await watch.finished()
            assert len(fleet.hosts["node-b"]._searches) == 0
            watch.change(_query("parse", _files("ahp-file:///node-b")))
            await watch.until(
                lambda: (
                    watch.status == "completed"
                    and watch.resources == ["ahp-file:///node-b/y.txt"] * 2
                )
            )
            await eventually(lambda: len(fleet.hosts["node-a"]._searches) == 0)
            assert len(fleet.hosts["node-b"]._searches) == 1
    finally:
        await fleet.aclose()


async def test_a_node_that_stays_is_sent_the_new_query_not_a_new_search(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        roots = _files("ahp-file:///node-a")
        async with watching(fleet, "ahp-search:/s1", _query("parse", roots)) as watch:
            await watch.finished()
            (before,) = fleet.hosts["node-a"]._searches._searches
            watch.change(_query("hello", roots))
            await watch.until(lambda: watch.resources == ["ahp-file:///node-a/src/x.txt"])
            assert list(fleet.hosts["node-a"]._searches._searches) == [before]
    finally:
        await fleet.aclose()


async def test_an_invalid_new_query_empties_the_results_and_fails(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        roots = _files("ahp-file:///node-a")
        async with watching(fleet, "ahp-search:/s1", _query("parse", roots)) as watch:
            await watch.finished()
            watch.change(_query("parse", _files("ahp-file:///typo")))
            await watch.until(lambda: watch.status == "failed")
            assert watch.state["results"] == []
            assert watch.state["lifecycle"]["error"]["errorType"] == "invalidQuery"
            # A valid one starts it again.
            watch.change(_query("parse", roots))
            await watch.until(lambda: watch.status == "completed" and bool(watch.resources))
    finally:
        await fleet.aclose()


async def test_only_a_query_change_may_be_dispatched_by_a_surface(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        roots = _files("ahp-file:///node-a")
        async with watching(fleet, "ahp-search:/s1", _query("parse", roots)) as watch:
            await watch.finished()
            watch.raw.dispatch(
                "ahp-search:/s1",
                {"type": "search/lifecycleChanged", "lifecycle": {"status": "running"}},
            )
            await watch.until(lambda: any("rejectionReason" in e for e in watch.envelopes))
            assert watch.status == "completed"
    finally:
        await fleet.aclose()


# ─── sessions and chats ──────────────────────────────────────────────────────


async def test_sessions_are_searched_on_every_node(tmp_path: Path) -> None:
    fleet, _, _ = _two(tmp_path)
    try:
        raw, _ = await _connect(fleet)
        for node, name in (("node-a", "echo:/sa"), ("node-b", "echo:/sb")):
            await raw.request(
                "createSession",
                {
                    "channel": name,
                    "provider": "echo",
                    "workingDirectories": [f"ahp-file:///{node}"],
                },
            )
        watch = await Watch.start(
            raw, "ahp-search:/s1", _query("new session", {"kind": "sessions"})
        )
        await watch.finished()
        assert watch.resources == ["echo:/sa", "echo:/sb"]
        assert {r["kind"] for r in watch.state["results"]} == {"session"}
        await watch.close()
    finally:
        await fleet.aclose()


async def test_a_session_the_connection_may_not_see_never_appears(run: Any) -> None:  # noqa: F811
    fleet, names = run
    owner, _ = await _connect(fleet, OWNER)
    other, _ = await _connect(fleet, OTHER)
    try:
        # The child session's title is the prompt its run started it with.
        mine = await Watch.start(owner, "ahp-search:/s1", _query("hi", {"kind": "sessions"}))
        theirs = await Watch.start(other, "ahp-search:/s1", _query("hi", {"kind": "sessions"}))
        await mine.finished()
        await theirs.finished()
        assert names["session"] in mine.resources
        assert names["session"] not in theirs.resources
        assert all(not r.startswith("flow:/r1") for r in theirs.resources)
        await mine.close()
        await theirs.close()
    finally:
        await owner.shutdown()
        await other.shutdown()


async def test_a_chat_the_connection_may_not_search_is_permission_denied(run: Any) -> None:  # noqa: F811
    fleet, names = run
    other, _ = await _connect(fleet, OTHER)
    try:
        query = _query("hi", {"kind": "chatMessages", "chats": [names["chat"]]})
        forbidden = await _refused(other, "ahp-search:/s1", query)
        unknown = await _refused(
            other,
            "ahp-search:/s2",
            _query("hi", {"kind": "chatMessages", "chats": ["ahp-chat:/never-was"]}),
        )
        assert forbidden.code == unknown.code == PERMISSION_DENIED
        # No node was asked for either.
        assert len(fleet.hosts["alpha"]._searches) == 0
    finally:
        await other.shutdown()


async def test_a_chat_the_connection_owns_is_searched_on_its_node(run: Any) -> None:  # noqa: F811
    fleet, names = run
    owner, _ = await _connect(fleet, OWNER)
    try:
        await owner.request("subscribe", {"channel": names["session"]})
        query = _query("hi", {"kind": "chatMessages", "chats": [names["chat"]]})
        watch = await Watch.start(owner, "ahp-search:/s1", query)
        await watch.finished()
        assert watch.status == "completed"
        assert {r["resource"] for r in watch.state["results"]} <= {names["chat"]}
        await watch.close()
    finally:
        await owner.shutdown()
