"""Steering an ACP turn: `AgentSpec.steer_method`, and the queued follow-up without it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ahp_host.provider.base import SteersTurns, UserMessage

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingSink, context

CHAT = "ahp-chat:/1"


async def _session(
    tmp_path: Path, steer_method: str | None, retract_method: str | None = None
) -> tuple[AcpSession, Path]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    log = tmp_path / "log"
    spec = AgentSpec(
        FAKE_AGENT,
        env={"FAKE_ACP_LOG": str(log)},
        steer_method=steer_method,
        retract_method=retract_method,
    )
    return await AcpProvider(ws, spec).create_session(context(ws)), log


def _text(sink: RecordingSink) -> str:
    return "".join(str(e[1]) for e in sink.events if e[0] == "text")


async def _ready(sink: RecordingSink) -> None:
    async def seen() -> None:
        while "ready" not in _text(sink):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(seen(), timeout=10)


def _prompts(log: Path) -> list[str]:
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    return [
        next(b["text"] for b in line["params"]["prompt"] if b["type"] == "text")
        for line in lines
        if line["method"] == "session/prompt"
    ]


def test_an_acp_session_steers() -> None:
    assert issubclass(AcpSession, SteersTurns)


async def test_steer_method_sends_the_message_into_the_turn(tmp_path: Path) -> None:
    session, log = await _session(tmp_path, "_acme/steer")
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="steerable"), sink))
    try:
        await _ready(sink)
        taken = await session.steer(CHAT, UserMessage(text="go left", chat_uri=CHAT))
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    assert taken is True
    assert "steered: go left" in _text(sink)
    assert _prompts(log) == ["steerable"]  # delivered as the steer request, not a prompt
    sent = [json.loads(x) for x in log.read_text().splitlines()]
    [request] = [x for x in sent if x["method"] == "_acme/steer"]
    assert request["params"]["sessionId"]
    assert request["params"]["prompt"] == [{"type": "text", "text": "go left"}]


@pytest.mark.parametrize("message_id", ["m1", None])
async def test_steer_request_carries_the_pending_entry_id(
    tmp_path: Path, message_id: str | None
) -> None:
    session, log = await _session(tmp_path, "_acme/steer")
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="steerable"), sink))
    try:
        await _ready(sink)
        taken = await session.steer(
            CHAT, UserMessage(text="go left", chat_uri=CHAT), message_id=message_id
        )
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    assert taken is True
    sent = [json.loads(x) for x in log.read_text().splitlines()]
    [request] = [x for x in sent if x["method"] == "_acme/steer"]
    if message_id is None:
        assert "messageId" not in request["params"]
    else:
        assert request["params"]["messageId"] == message_id


async def test_an_agent_error_is_reported_and_the_turn_survives(tmp_path: Path) -> None:
    session, _ = await _session(tmp_path, "_acme/steer")
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="steererror"), sink))
    try:
        await _ready(sink)
        taken = await session.steer(CHAT, UserMessage(text="go left", chat_uri=CHAT))
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    assert taken is False  # the host keeps the message and runs it as the next turn
    notices = [e[1] for e in sink.events if e[0] == "notice"]
    assert len(notices) == 1
    assert "not now" in notices[0]
    assert "refused" in _text(sink)
    assert not [e for e in sink.events if e[0] == "failed"]


async def test_without_steer_method_the_message_is_a_follow_up(tmp_path: Path) -> None:
    session, log = await _session(tmp_path, None)
    release = tmp_path / "release"
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text=f"held {release}"), sink))
    try:
        await _ready(sink)
        taken = await session.steer(CHAT, UserMessage(text="and then this", chat_uri=CHAT))
        assert taken is True
        assert _prompts(log) == [f"held {release}"]  # queued, not sent into the running turn
        release.write_text("go")
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    assert _prompts(log) == [f"held {release}", "and then this"]
    text = _text(sink)
    assert text.index("first done") < text.index("echo: and then this")
    assert not [e for e in sink.events if e[0] == "failed"]


async def test_a_steer_outside_a_turn_is_refused(tmp_path: Path) -> None:
    for method in (None, "_acme/steer"):
        session, _ = await _session(tmp_path, method)
        try:
            assert await session.steer(CHAT, UserMessage(text="hi", chat_uri=CHAT)) is False
            sink = RecordingSink()
            await session.send_user_message(UserMessage(text="hello"), sink)
            assert await session.steer(CHAT, UserMessage(text="late", chat_uri=CHAT)) is False
        finally:
            await session.aclose()


async def test_follow_ups_are_dropped_with_a_notice_when_the_turn_is_cancelled(
    tmp_path: Path,
) -> None:
    session, log = await _session(tmp_path, None)
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text="slow"), sink))
    try:
        while not (log.exists() and "session/prompt" in log.read_text()):
            await asyncio.sleep(0.01)
        assert await session.steer(CHAT, UserMessage(text="after", chat_uri=CHAT)) is True
        await session.cancel_chat(CHAT)
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    assert _prompts(log) == ["slow"]
    assert any("queued steering" in str(e[1]) for e in sink.events if e[0] == "notice")


def test_steer_method_option_is_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options(
        {"command": ["agent"], "steer_method": "_vendor/steer"}, roots, tmp_path
    )
    assert isinstance(provider, AcpProvider)
    assert provider.spec.steer_method == "_vendor/steer"
    for bad in ("", "  ", 5, ["_x"]):
        with pytest.raises(ConfigError):
            provider_from_options({"command": ["agent"], "steer_method": bad}, roots, tmp_path)


def test_retract_method_option_is_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options(
        {"command": ["agent"], "retract_method": "_vendor/retract"}, roots, tmp_path
    )
    assert isinstance(provider, AcpProvider)
    assert provider.spec.retract_method == "_vendor/retract"
    for bad in ("", "  ", 5, ["_x"]):
        with pytest.raises(ConfigError):
            provider_from_options({"command": ["agent"], "retract_method": bad}, roots, tmp_path)


async def test_queued_follow_ups_are_reported_when_the_turn_task_is_cancelled(
    tmp_path: Path,
) -> None:
    session, _ = await _session(tmp_path, None)
    release = tmp_path / "never"
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text=f"held {release}"), sink))
    try:
        await _ready(sink)
        assert await session.steer(CHAT, UserMessage(text="later", chat_uri=CHAT)) is True
        turn.cancel()  # the host cancelling the turn task
        with pytest.raises(asyncio.CancelledError):
            await turn
    finally:
        release.write_text("go")
        await session.aclose()
    assert any("queued steering" in str(e[1]) for e in sink.events if e[0] == "notice")


async def test_queued_follow_ups_are_reported_when_the_session_closes(tmp_path: Path) -> None:
    session, _ = await _session(tmp_path, None)
    release = tmp_path / "release"
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text=f"held {release}"), sink))
    try:
        await _ready(sink)
        assert await session.steer(CHAT, UserMessage(text="later", chat_uri=CHAT)) is True
        await session.aclose()
        assert any("queued steering" in str(e[1]) for e in sink.events if e[0] == "notice")
    finally:
        release.write_text("go")
        await asyncio.wait({turn}, timeout=10)


async def _steer_then_unsteer(
    tmp_path: Path, words: str, retract_method: str | None
) -> tuple[bool, bool, list[dict[str, Any]], str]:
    session, log = await _session(tmp_path, "_acme/steer", retract_method)
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text=words), sink))
    try:
        await _ready(sink)
        taken = await session.steer(
            CHAT, UserMessage(text="go left", chat_uri=CHAT), message_id="m1"
        )
        retracted = await asyncio.wait_for(session.unsteer(CHAT, "m1"), timeout=10)
        if retract_method is None:
            turn.cancel()
        else:
            await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    sent = [json.loads(x) for x in log.read_text().splitlines()]
    return taken, retracted, [x for x in sent if x["method"] == "_acme/retract"], _text(sink)


async def test_an_agent_that_retracts_removes_the_message(tmp_path: Path) -> None:
    taken, retracted, requests, _ = await _steer_then_unsteer(
        tmp_path, "retractable", "_acme/retract"
    )
    assert taken is True
    assert retracted is True
    [request] = requests
    assert request["params"]["messageId"] == "m1"
    assert request["params"]["sessionId"]
    assert set(request["params"]) == {"sessionId", "messageId"}


async def test_an_agent_that_already_used_the_message_does_not_retract(tmp_path: Path) -> None:
    _, retracted, requests, _ = await _steer_then_unsteer(
        tmp_path, "unretractable", "_acme/retract"
    )
    assert retracted is False
    assert len(requests) == 1


async def test_without_retract_method_nothing_is_sent_and_nothing_is_retracted(
    tmp_path: Path,
) -> None:
    taken, retracted, requests, _ = await _steer_then_unsteer(tmp_path, "retractable", None)
    assert taken is True
    assert retracted is False
    assert requests == []


async def test_unsteer_without_a_running_turn_is_false(tmp_path: Path) -> None:
    session, _ = await _session(tmp_path, "_acme/steer", "_acme/retract")
    try:
        assert await session.unsteer(CHAT, "m1") is False
    finally:
        await session.aclose()


async def test_a_stop_that_raced_the_prompt_does_not_send_queued_follow_ups(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    log = tmp_path / "log"
    spec = AgentSpec(FAKE_AGENT, env={"FAKE_ACP_LOG": str(log)}, cancel_grace_s=0.5)
    session = await AcpProvider(ws, spec).create_session(context(ws))
    release = tmp_path / "release"
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text=f"held {release}"), sink))
    try:
        await _ready(sink)
        assert await session.steer(CHAT, UserMessage(text="after", chat_uri=CHAT)) is True
        assert await session.request_stop(CHAT) is True
        release.write_text("go")  # the prompt still ends `end_turn`: the stop lost the race
        await asyncio.wait_for(turn, timeout=10)
    finally:
        release.write_text("go")
        await session.aclose()
    assert _prompts(log) == [f"held {release}"]
    assert any("queued steering" in str(e[1]) for e in sink.events if e[0] == "notice")
