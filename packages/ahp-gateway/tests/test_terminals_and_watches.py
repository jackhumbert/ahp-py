"""Terminals and resource watches on a two-machine fleet.

Real rooted hosts as nodes (each with a fake terminal backend that runs nothing, as
ahp-host's own tests do), reached through the gateway by a raw AHP client.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from ahp_client import AhpClient, RpcError
from ahp_client.client import ActionEvent, Subscription
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.core.resources import (
    RootedFilesystemResourceProvider,
    native_path_from_file_uri,
)
from ahp_host.core.resources_windows import WindowsRootedFilesystemResourceProvider
from ahp_host.core.terminals import OutputSink, TerminalRequest
from ahp_host.core.watches import PollingResourceWatcher
from ahp_host.provider.echo import EchoProvider

from ahp_gateway.registry import NodeRecord
from tests.fleet import DEV, Fleet, everyone_is_a_dev


class _Process:
    is_pty = True

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.killed = False

    async def write(self, data: bytes) -> None:
        self.written.append(data)

    async def resize(self, cols: int, rows: int) -> None:
        pass

    async def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int | None:
        return 0


class _Backend:
    def __init__(self) -> None:
        self.processes: list[_Process] = []
        self.sink: OutputSink | None = None

    async def create(self, request: TerminalRequest, output: OutputSink) -> _Process:
        self.sink = output
        process = _Process()
        self.processes.append(process)
        return process

    async def emit(self, chunk: bytes) -> None:
        assert self.sink is not None
        result = self.sink(chunk)
        if asyncio.iscoroutine(result):
            await result


class _PlainWrites(WindowsRootedFilesystemResourceProvider):
    """The read-only Windows jail with plain writes added: these tests are about routing."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writable = True

    async def write(self, uri: str, data: bytes, **_: Any) -> None:
        native_path_from_file_uri(uri).write_bytes(data)

    async def mkdir(self, uri: str) -> None:
        native_path_from_file_uri(uri).mkdir()

    async def delete(self, uri: str, **_: Any) -> None:
        native_path_from_file_uri(uri).unlink()

    async def move(self, source: str, destination: str, **_: Any) -> None:
        native_path_from_file_uri(source).rename(native_path_from_file_uri(destination))

    async def copy(self, source: str, destination: str, **_: Any) -> None:
        shutil.copyfile(native_path_from_file_uri(source), native_path_from_file_uri(destination))


def _resources(root: Path) -> Any:
    if sys.platform == "win32":
        return _PlainWrites(root)
    return RootedFilesystemResourceProvider(root, writable=True)


def _host(root: Path, backend: _Backend) -> Host:
    return Host(
        EchoProvider(provider_id="claude"),
        LoopbackSingleUserPolicy(),
        resources=_resources(root),
        default_directory=root.resolve().as_uri(),
        terminals=backend,
        watcher=PollingResourceWatcher(interval=0.05),
    )


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.backends = {"mac": _Backend(), "box": _Backend()}
        self.roots = {}
        for name in self.backends:
            root = tmp_path / name / "Github"
            root.mkdir(parents=True)
            (root / "a.txt").write_text("a")
            self.roots[name] = root
        self.fleet = Fleet(
            {name: _host(self.roots[name], self.backends[name]) for name in self.backends},
            [NodeRecord("mac", "mem://mac", DEV), NodeRecord("box", "mem://box", DEV)],
            everyone_is_a_dev,
        )

    async def connect(self) -> AhpClient:
        raw = AhpClient(self.fleet.surface_transport())
        await raw.connect()
        await raw.initialize(client_id="picker")
        return raw


@pytest.fixture
async def world(tmp_path: Path) -> Any:
    world = World(tmp_path)
    try:
        yield world
    finally:
        await world.fleet.aclose()


async def _until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def _collect(
    subscription: Subscription, kind: str, into: list[dict[str, Any]]
) -> asyncio.Task[None]:
    async def gather() -> None:
        async for event in subscription:
            if isinstance(event, ActionEvent) and event.envelope["action"]["type"] == kind:
                into.append(event.envelope["action"])

    return asyncio.create_task(gather())


async def _terminal(raw: AhpClient, channel: str, **extra: Any) -> None:
    await raw.request(
        "createTerminal",
        {"channel": channel, "claim": {"kind": "client", "clientId": "picker"}, **extra},
    )


async def test_a_terminal_lives_on_the_node_its_folder_names(world: World) -> None:
    raw = await world.connect()
    channel = "agenthost-terminal:/box-1"
    await _terminal(raw, channel, cwd="ahp-file:///box")
    assert len(world.backends["box"].processes) == 1
    assert world.backends["mac"].processes == []
    # The pipelined subscribe routes with no ask-every-node churn.
    _, subscription = await raw.subscribe(channel)
    data: list[dict[str, Any]] = []
    task = _collect(subscription, "terminal/data", data)
    await world.backends["box"].emit(b"hello box")
    await _until(lambda: any("hello box" in d["data"] for d in data))
    raw.dispatch(channel, {"type": "terminal/input", "data": "ls\r"})
    await _until(lambda: world.backends["box"].processes[0].written == [b"ls\r"])
    assert world.backends["mac"].processes == []
    await raw.request("disposeTerminal", {"channel": channel})
    assert world.backends["box"].processes[0].killed
    task.cancel()


async def test_a_terminal_naming_no_node_goes_to_the_default_node(world: World) -> None:
    raw = await world.connect()
    channel = "agenthost-terminal:/anywhere"
    await _terminal(raw, channel)
    # Inventory order: box is first.
    assert len(world.backends["box"].processes) == 1
    assert world.backends["mac"].processes == []
    await raw.subscribe(channel)
    await world.backends["box"].emit(b"x")
    await raw.request("disposeTerminal", {"channel": channel})
    assert world.backends["box"].processes[0].killed


async def test_a_second_terminal_routes_to_its_own_node(world: World) -> None:
    raw = await world.connect()
    await _terminal(raw, "agenthost-terminal:/m", cwd="ahp-file:///mac")
    await _terminal(raw, "agenthost-terminal:/b", cwd="ahp-file:///box")
    await raw.request("disposeTerminal", {"channel": "agenthost-terminal:/m"})
    assert world.backends["mac"].processes[0].killed
    assert not world.backends["box"].processes[0].killed


async def test_a_resource_watch_reports_on_its_node_with_rewritten_uris(world: World) -> None:
    raw = await world.connect()
    made = await raw.request("createResourceWatch", {"uri": "ahp-file:///mac", "recursive": True})
    channel = made["channel"]
    _, subscription = await raw.subscribe(channel)
    changes: list[dict[str, Any]] = []
    task = _collect(subscription, "resourceWatch/changed", changes)
    await asyncio.sleep(0.5)
    (world.roots["box"] / "other.txt").write_text("nope")
    (world.roots["mac"] / "new.txt").write_text("new")
    await _until(lambda: bool(changes), timeout=10)
    uris = [c["uri"] for action in changes for c in action["changes"]["items"]]
    assert "ahp-file:///mac/new.txt" in uris
    assert not any("other.txt" in uri for uri in uris)
    task.cancel()


async def test_a_resource_watch_naming_no_node_is_refused_with_a_reason(world: World) -> None:
    raw = await world.connect()
    with pytest.raises(RpcError) as caught:
        await raw.request("createResourceWatch", {"uri": "ahp-file:///"})
    assert caught.value.code == -32602


async def _both(
    world: World, act: Callable[[AhpClient, str], Awaitable[None]], check: Callable[[Path], None]
) -> None:
    raw = await world.connect()
    for name in ("mac", "box"):
        await act(raw, name)
        check(world.roots[name])


async def test_resource_write_mkdir_delete_reach_the_right_node(world: World) -> None:
    raw = await world.connect()
    await raw.request("resourceMkdir", {"uri": "ahp-file:///box/sub"})
    assert (world.roots["box"] / "sub").is_dir()
    assert not (world.roots["mac"] / "sub").exists()
    await raw.request(
        "resourceWrite",
        {"uri": "ahp-file:///mac/sub.txt", "data": "aGk=", "encoding": "base64"},
    )
    assert (world.roots["mac"] / "sub.txt").read_text() == "hi"
    assert not (world.roots["box"] / "sub.txt").exists()
    await raw.request("resourceDelete", {"uri": "ahp-file:///mac/a.txt"})
    assert not (world.roots["mac"] / "a.txt").exists()
    assert (world.roots["box"] / "a.txt").exists()


async def test_resource_move_and_copy_within_a_node(world: World) -> None:
    raw = await world.connect()
    await raw.request(
        "resourceCopy", {"source": "ahp-file:///box/a.txt", "destination": "ahp-file:///box/c.txt"}
    )
    assert (world.roots["box"] / "c.txt").read_text() == "a"
    await raw.request(
        "resourceMove", {"source": "ahp-file:///box/c.txt", "destination": "ahp-file:///box/d.txt"}
    )
    assert (world.roots["box"] / "d.txt").exists()
    assert not (world.roots["box"] / "c.txt").exists()
    assert not (world.roots["mac"] / "d.txt").exists()


@pytest.mark.parametrize("method", ["resourceMove", "resourceCopy"])
async def test_a_cross_node_move_or_copy_is_refused_clearly(world: World, method: str) -> None:
    raw = await world.connect()
    with pytest.raises(RpcError) as caught:
        await raw.request(
            method,
            {"source": "ahp-file:///mac/a.txt", "destination": "ahp-file:///box/z.txt"},
        )
    assert caught.value.code == -32602
    assert "more than one node" in caught.value.message
    assert (world.roots["mac"] / "a.txt").exists()
    assert not (world.roots["box"] / "z.txt").exists()
