"""A client stop: `session/cancel`, then the turn keeps relaying until the agent answers it."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from ahp_host.provider.base import FinishesCancelledTurns, UserMessage

from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec

from .fakes import FAKE_AGENT, RecordingSink, context

CHAT = "ahp-chat:/1"


async def _session(
    tmp_path: Path, turn_timeout: float | None = None, grace: float | None = 30.0
) -> AcpSession:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    spec = AgentSpec(FAKE_AGENT, turn_timeout=turn_timeout, cancel_grace_s=grace)
    return await AcpProvider(ws, spec).create_session(context(ws))


async def _ready(sink: RecordingSink) -> None:
    async def seen() -> None:
        while not any(e[0] == "text" and "ready" in str(e[1]) for e in sink.events):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(seen(), timeout=10)


def test_an_acp_session_finishes_cancelled_turns() -> None:
    assert issubclass(AcpSession, FinishesCancelledTurns)


async def test_a_stopped_turn_relays_the_in_flight_tool_until_the_agent_answers(
    tmp_path: Path,
) -> None:
    session = await _session(tmp_path)
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="stopworking"), sink))
    try:
        await _ready(sink)
        assert await session.request_stop(CHAT) is True
        # The agent has been asked to stop, and has not answered: the turn is still running.
        await asyncio.sleep(0.1)
        assert not turn.done()
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    completed = [e for e in sink.events if e[0] == "completed"]
    assert [(e[1], e[2]) for e in completed] == [("busy1", True)]
    assert not [e for e in sink.events if e[0] == "failed"]


async def test_a_stop_with_no_prompt_in_flight_is_not_taken(tmp_path: Path) -> None:
    session = await _session(tmp_path)
    try:
        assert await session.request_stop(CHAT) is False
    finally:
        await session.aclose()


async def test_an_agent_that_never_answers_is_given_up_on(tmp_path: Path) -> None:
    session = await _session(tmp_path, grace=0.5)
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="stopsilent"), sink))
    try:
        await _ready(sink)
        assert await session.request_stop(CHAT) is True
        began = time.monotonic()
        await asyncio.wait_for(turn, timeout=10)
        waited = time.monotonic() - began
    finally:
        await session.aclose()
    assert 0.4 < waited < 5
    assert not [e for e in sink.events if e[0] == "failed"]


async def test_the_turn_timeout_bounds_the_wait_when_it_comes_first(tmp_path: Path) -> None:
    session = await _session(tmp_path, turn_timeout=1.0)
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="stopsilent"), sink))
    try:
        await _ready(sink)
        assert await session.request_stop(CHAT) is True
        began = time.monotonic()
        await asyncio.wait_for(turn, timeout=10)
        assert time.monotonic() - began < 5  # far inside cancel_grace_s
    finally:
        await session.aclose()


async def test_without_cancel_grace_s_a_stop_is_not_taken(tmp_path: Path) -> None:
    session = await _session(tmp_path, grace=None)
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="stopworking"), sink))
    try:
        await _ready(sink)
        assert await session.request_stop(CHAT) is False
        assert not turn.done()
        await session.cancel_chat(CHAT)  # the host's usual stop
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
