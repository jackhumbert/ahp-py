"""A host-run command's output is shown as an AHP terminal once a tool call references it."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.provider.base import UserMessage

from ahp_host_acp import terminals
from ahp_host_acp.client_methods import ClientMethods
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec
from ahp_host_acp.roots import Roots
from ahp_host_acp.terminals import TerminalFeed

from .fakes import FAKE_AGENT, RecordingPublisher, RecordingSink, context
from .hosting import connect, found, open_session, shut, state

WAIT = 15.0


class RecordingTerminal:
    """The writing end of an AHP terminal, as a test sees it."""

    def __init__(self, title: str, claim: dict[str, Any], *, fail_writes: bool = False) -> None:
        self.title = title
        self.claim = claim
        self.resource = f"ahp-terminal:/{title}"
        self.writes: list[str] = []
        self.exits: list[int | None] = []
        self.fail_writes = fail_writes
        self._changed = asyncio.Event()

    @property
    def text(self) -> str:
        return "".join(self.writes)

    async def write(self, data: str) -> None:
        if self.fail_writes:
            raise RuntimeError("the terminal is gone")
        self.writes.append(data)
        self._changed.set()

    async def exited(self, exit_code: int | None = None) -> None:
        self.exits.append(exit_code)
        self._changed.set()

    async def until(self, ready: Callable[[], bool]) -> None:
        async def loop() -> None:
            while not ready():
                self._changed.clear()
                await self._changed.wait()

        await asyncio.wait_for(loop(), WAIT)


class TerminalPublisher(RecordingPublisher):
    def __init__(self, *, fail_open: bool = False, fail_writes: bool = False) -> None:
        super().__init__()
        self.opened: list[RecordingTerminal] = []
        self.fail_open = fail_open
        self.fail_writes = fail_writes
        self._opened = asyncio.Event()

    async def open_terminal(
        self,
        title: str,
        *,
        chat: str | None = None,
        cwd: str | None = None,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> RecordingTerminal:
        if self.fail_open:
            raise RuntimeError("no terminals today")
        terminal = RecordingTerminal(
            title,
            {"chat": chat, "turn_id": turn_id, "tool_call_id": tool_call_id},
            fail_writes=self.fail_writes,
        )
        self.opened.append(terminal)
        self._opened.set()
        return terminal

    async def first(self) -> RecordingTerminal:
        while not self.opened:
            self._opened.clear()
            await asyncio.wait_for(self._opened.wait(), WAIT)
        return self.opened[0]


async def _session(tmp_path: Path, publisher: TerminalPublisher) -> AcpSession:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    spec = AgentSpec(FAKE_AGENT, env={}, client_methods=True)
    return await AcpProvider(ws, spec).create_session(context(ws, publisher))


def _python(code: str) -> dict[str, Any]:
    return {"command": sys.executable, "args": ["-u", "-c", code]}


def _gated(gate: Path, before: bytes, after: bytes) -> dict[str, Any]:
    """A command that writes *before*, waits for *gate* to exist, then writes *after*."""
    code = (
        "import os, sys\n"
        f"out = sys.stdout.buffer\nout.write({before!r}); out.flush()\n"
        f"while not os.path.exists({str(gate)!r}):\n    pass\n"
        f"out.write({after!r}); out.flush()\n"
    )
    return _python(code)


def _call(status: str, call_id: str = "c1") -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call" if status == "in_progress" else "tool_call_update",
        "toolCallId": call_id,
        "title": "Run it",
        "kind": "execute",
        "status": status,
        "content": [
            {"type": "content", "content": {"type": "text", "text": "before"}},
            {"type": "terminal", "terminalId": "$terminal"},
            {"type": "terminal", "terminalId": "nothing-like-it"},
        ],
    }


async def _flow(session: AcpSession, steps: list[dict[str, Any]], sink: RecordingSink) -> str:
    await session.send_user_message(UserMessage(text="termflow " + json.dumps(steps)), sink)
    return "".join(str(e[1]) for e in sink.events if e[0] == "text")


def _completed(sink: RecordingSink, call_id: str = "c1") -> list[dict[str, Any]]:
    [event] = [e for e in sink.events if e[0] == "completed" and e[1] == call_id]
    content: list[dict[str, Any]] = event[3]["content"]
    return content


async def test_output_is_live_in_order_and_ends_with_the_exit_code(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    session = await _session(tmp_path, publisher)
    gate = tmp_path / "gate"
    sink = RecordingSink()
    steps: list[dict[str, Any]] = [
        {"create": _gated(gate, b"start\n", b"end\n")},
        {"await_output": True},
        {"update": _call("in_progress")},
        {"wait": True},
        {"update": _call("completed")},
    ]
    turn = asyncio.create_task(_flow(session, steps, sink))
    try:
        terminal = await publisher.first()
        # The output from before the first reference comes first, while it still runs.
        await terminal.until(lambda: "start\n" in terminal.text)
        assert terminal.exits == []
        assert terminal.text == "start\n"
        gate.write_text("go")
        assert await asyncio.wait_for(turn, WAIT) == "done"
        await terminal.until(lambda: bool(terminal.exits))
        assert terminal.text == "start\nend\n"
        assert terminal.exits == [0]
        assert len(publisher.opened) == 1
        assert "-c" in terminal.title
        assert terminal.claim["chat"] == "ahp-chat:/1"
        assert terminal.claim["tool_call_id"] == "c1"
        reference = {
            "type": "terminal",
            "resource": terminal.resource,
            "title": terminal.title,
            "isPty": False,
        }
        # In the content's own order; the unknown terminal id is left out.
        assert sink.outputs["c1"] == [
            {"type": "text", "text": "before"},
            reference,
        ]
        assert _completed(sink) == [
            {"type": "text", "text": "before"},
            {**reference, "result": {"exitCode": 0}},
        ]
    finally:
        gate.write_text("go")
        await session.aclose()


async def test_split_utf8_character_is_not_mangled(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    session = await _session(tmp_path, publisher)
    gate = tmp_path / "gate"
    # "é" is two bytes, written a read apart, the first before the terminal is shown.
    steps: list[dict[str, Any]] = [
        {"create": _gated(gate, b"caf\xc3", b"\xa9\n")},
        {"await_output": True},
        {"update": _call("in_progress")},
        {"wait": True},
    ]
    turn = asyncio.create_task(_flow(session, steps, RecordingSink()))
    try:
        terminal = await publisher.first()
        await terminal.until(lambda: terminal.text == "caf")
        gate.write_text("go")
        await asyncio.wait_for(turn, WAIT)
        await terminal.until(lambda: bool(terminal.exits))
        assert terminal.text == "café\n"
    finally:
        gate.write_text("go")
        await session.aclose()


async def test_a_terminal_first_referenced_after_release_is_still_shown(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    session = await _session(tmp_path, publisher)
    sink = RecordingSink()
    steps: list[dict[str, Any]] = [
        {"create": _python("import sys; sys.stdout.buffer.write(b'x\\n')")},
        {"wait": True},
        {"release": True},
        {"update": _call("completed")},
    ]
    try:
        await _flow(session, steps, sink)
        [terminal] = publisher.opened
        await terminal.until(lambda: bool(terminal.exits))
        assert terminal.text == "x\n"
        assert terminal.exits == [0]
        assert [item["type"] for item in _completed(sink)] == ["text", "terminal"]
        # A second reference reuses the same resource.
        later = RecordingSink()
        await _flow(session, [{"update": {**_call("completed"), "content": [_later()]}}], later)
        assert [item["resource"] for item in _completed(later)] == [terminal.resource]
        assert len(publisher.opened) == 1
    finally:
        await session.aclose()


def _later() -> dict[str, Any]:
    return {"type": "terminal", "terminalId": "term-1"}


async def test_a_released_terminal_is_forgotten_when_its_turn_ends(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    session = await _session(tmp_path, publisher)
    steps: list[dict[str, Any]] = [
        {"create": _python("print('x')")},
        {"wait": True},
        {"release": True},
    ]
    try:
        await _flow(session, steps, RecordingSink())
        later = RecordingSink()
        await _flow(session, [{"update": {**_call("completed"), "content": [_later()]}}], later)
        assert _completed(later) == []
        assert publisher.opened == []
    finally:
        await session.aclose()


async def test_a_terminal_no_call_references_opens_nothing(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    session = await _session(tmp_path, publisher)
    steps: list[dict[str, Any]] = [
        {"create": _python("print('x')")},
        {"wait": True},
        {"release": True},
    ]
    try:
        assert await _flow(session, steps, RecordingSink()) == "done"
        assert publisher.opened == []
    finally:
        await session.aclose()


@pytest.mark.parametrize("failure", ["open", "write"])
async def test_a_failing_publisher_leaves_the_agent_alone(tmp_path: Path, failure: str) -> None:
    publisher = TerminalPublisher(fail_open=failure == "open", fail_writes=failure == "write")
    session = await _session(tmp_path, publisher)
    sink = RecordingSink()
    steps: list[dict[str, Any]] = [
        {"create": _python("print('x')")},
        {"update": _call("in_progress")},
        {"wait": True},
        {"update": _call("completed")},
        {"release": True},
    ]
    try:
        assert await _flow(session, steps, sink) == "done"
        assert not [e for e in sink.events if e[0] == "failed"]
        types = [item["type"] for item in _completed(sink)]
        assert types == (["text"] if failure == "open" else ["text", "terminal"])
    finally:
        await session.aclose()


async def test_a_running_command_is_marked_exited_when_the_session_closes(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    session = await _session(tmp_path, publisher)
    gate = tmp_path / "never"
    steps: list[dict[str, Any]] = [
        {"create": _gated(gate, b"up\n", b"")},
        {"await_output": True},
        {"update": _call("in_progress")},
    ]
    await _flow(session, steps, RecordingSink())
    [terminal] = publisher.opened
    await terminal.until(lambda: terminal.text == "up\n")
    assert terminal.exits == []
    await session.aclose()
    assert len(terminal.exits) == 1


async def test_another_sessions_terminal_is_not_surfaced(tmp_path: Path) -> None:
    publisher = TerminalPublisher()
    methods = ClientMethods(
        roots=Roots((tmp_path,)),
        policy=None,
        env_allow=None,
        cwd=lambda: tmp_path,
        publisher=lambda: cast(Any, publisher),
    )
    created = await methods.handle(
        "terminal/create", {"sessionId": "s1", **_python("print('mine')")}, None
    )
    terminal_id = created["terminalId"]
    try:
        for other in ("s2", None):
            assert (
                await methods.show(
                    terminal_id,
                    session_id=other,
                    chat="ahp-chat:/2",
                    sink=None,
                    tool_call_id="c",
                )
                is None
            )
        assert publisher.opened == []
        shown = await methods.show(
            terminal_id, session_id="s1", chat="ahp-chat:/1", sink=None, tool_call_id="c"
        )
        assert shown is not None
        # Once shown, still only to the session that owns it.
        assert (
            await methods.show(
                terminal_id, session_id="s2", chat="ahp-chat:/2", sink=None, tool_call_id="d"
            )
            is None
        )
        again = await methods.show(
            terminal_id, session_id="s1", chat="ahp-chat:/1", sink=None, tool_call_id="d"
        )
        assert again is not None
        assert again["resource"] == shown["resource"]
        assert len(publisher.opened) == 1
    finally:
        await methods.aclose()


class _Done:
    returncode: int | None = 0

    async def wait(self) -> int:
        return 0


async def test_a_full_queue_skips_output_and_says_so() -> None:
    gate = asyncio.Event()

    class SlowTerminal(RecordingTerminal):
        async def write(self, data: str) -> None:
            await gate.wait()
            await super().write(data)

    terminal = SlowTerminal("t", {})
    # The first write (the buffered output) holds the writer, so the queue fills behind it.
    feed = TerminalFeed(terminal, _Done(), buffered=b"x", dropped=False, finished=False)
    for _ in range(terminals.QUEUE_LIMIT + 5):
        feed.add(b"a")
    feed.add(b"\xc3")
    feed.close()
    gate.set()
    await terminal.until(lambda: bool(terminal.exits))
    skipped = 6
    assert terminal.text == "x" + "a" * terminals.QUEUE_LIMIT + terminals.skipped_line(skipped)
    assert terminal.exits == [0]


async def test_output_the_buffer_already_dropped_is_announced() -> None:
    terminal = RecordingTerminal("t", {})
    feed = TerminalFeed(terminal, _Done(), buffered=b"tail\n", dropped=True, finished=True)
    await terminal.until(lambda: bool(terminal.exits))
    assert terminal.text == terminals.DROPPED_LINE + "tail\n"
    await feed.aclose()


async def test_a_client_sees_the_command_live_and_then_its_exit(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    gate = tmp_path / "gate"
    provider = AcpProvider(ws, AgentSpec(FAKE_AGENT, client_methods=True))
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)

    def references(value: Any) -> list[Any]:
        return found(value, lambda m: m.get("type") == "terminal" and "resource" in m)

    async def terminal_state(resource: str) -> dict[str, Any]:
        response = await wire.request("subscribe", {"channel": resource})
        return dict(response["result"]["snapshot"]["state"])

    def output(terminal: dict[str, Any]) -> str:
        return "".join(str(part.get("value", "")) for part in terminal["content"])

    try:
        chat = await open_session(wire, "acp:/s", "acp")
        steps: list[dict[str, Any]] = [
            {"create": _gated(gate, b"start\n", b"end\n")},
            {"await_output": True},
            {"update": _call("in_progress")},
            {"wait": True},
            {"update": _call("completed")},
        ]
        await wire.dispatch(
            chat,
            {
                "type": "chat/turnStarted",
                "turnId": "t1",
                "startedAt": "1970-01-01T00:00:01.000Z",
                "message": {
                    "text": "termflow " + json.dumps(steps),
                    "origin": {"kind": "user"},
                },
            },
        )
        assert await wire.until(lambda: bool(references(state(host, chat).get("activeTurn"))))
        resource = references(state(host, chat)["activeTurn"])[0]["resource"]
        assert await wire.until(lambda: output(state(host, resource)) == "start\n")
        live = await terminal_state(resource)
        assert live["lifecycle"] == {"status": "running"}
        assert live["claim"] == {
            "kind": "session",
            "session": "acp:/s",
            "chat": chat,
            "turnId": "t1",
            "toolCallId": "c1",
        }

        gate.write_text("go")
        assert await wire.until(lambda: bool(state(host, chat).get("turns")))
        [turn] = state(host, chat)["turns"]
        [reference] = references(turn)
        assert reference["resource"] == resource
        assert reference["result"] == {"exitCode": 0}
        assert await wire.until(lambda: state(host, resource)["lifecycle"]["status"] == "exited")
        ended = await terminal_state(resource)
        assert ended["lifecycle"] == {"status": "exited", "exitCode": 0}
        assert output(ended) == "start\nend\n"
    finally:
        gate.write_text("go")
        await shut(host, wire, serving)
