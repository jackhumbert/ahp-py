"""`AgentSpec.turn_timeout`: a turn that runs too long is cancelled, and the session lives on."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ahp_host.provider.base import UserMessage

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingSink, context


async def _session(tmp_path: Path, timeout: float | None, log: Path) -> AcpSession:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    spec = AgentSpec(FAKE_AGENT, env={"FAKE_ACP_LOG": str(log)}, turn_timeout=timeout)
    return await AcpProvider(ws, spec).create_session(context(ws))


async def _turn(session: AcpSession, words: str) -> RecordingSink:
    sink = RecordingSink()
    await session.send_user_message(UserMessage(text=words), sink)
    return sink


def _methods(log: Path) -> list[str]:
    return [json.loads(line)["method"] for line in log.read_text().splitlines()]


async def test_a_slow_turn_is_cancelled_and_says_why(tmp_path: Path) -> None:
    log = tmp_path / "log"
    session = await _session(tmp_path, 0.5, log)
    try:
        sink = await _turn(session, "slow")
    finally:
        await session.aclose()
    failed = [e for e in sink.events if e[0] == "failed"]
    assert failed == [
        (
            "failed",
            "The turn took longer than 0.5 seconds and was cancelled (turn_timeout).",
            "acp.turnTimeout",
        )
    ]
    assert "session/cancel" in _methods(log)


async def test_the_session_takes_the_next_turn_after_a_timeout(tmp_path: Path) -> None:
    session = await _session(tmp_path, 0.5, tmp_path / "log")
    try:
        first = await _turn(session, "slow")
        second = await _turn(session, "hello")
    finally:
        await session.aclose()
    assert [e for e in first.events if e[0] == "failed"]
    assert not [e for e in second.events if e[0] == "failed"]
    assert "".join(str(e[1]) for e in second.events if e[0] == "text")


async def test_a_turn_inside_the_deadline_is_untouched(tmp_path: Path) -> None:
    log = tmp_path / "log"
    session = await _session(tmp_path, 30, log)
    try:
        sink = await _turn(session, "hello")
    finally:
        await session.aclose()
    assert not [e for e in sink.events if e[0] == "failed"]
    assert "session/cancel" not in _methods(log)


async def test_no_timeout_by_default(tmp_path: Path) -> None:
    assert AgentSpec(FAKE_AGENT).turn_timeout is None


def test_turn_timeout_option_is_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options({"command": ["agent"], "turn_timeout": 12}, roots, tmp_path)
    assert isinstance(provider, AcpProvider)
    assert provider.spec.turn_timeout == 12.0
    for bad in (0, -1, True, "5"):
        with pytest.raises(ConfigError):
            provider_from_options({"command": ["agent"], "turn_timeout": bad}, roots, tmp_path)


def test_turn_timeout_is_a_config_file_key(tmp_path: Path) -> None:
    from ahp_host_acp.agent import from_config

    config = tmp_path / "agent.toml"
    config.write_text('command = ["agent"]\nturn_timeout = 90\n')
    provider = from_config(config, roots=[tmp_path], state_dir=tmp_path / "state")
    assert provider.spec.turn_timeout == 90.0


class _AskingSink(RecordingSink):
    """A user who never answers a permission question; records that it was withdrawn."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = asyncio.Event()
        self.withdrawn = False

    async def confirm_tool_call(self, call: Any) -> Any:
        self.asked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.withdrawn = True
            raise


async def test_a_timeout_during_a_permission_question_answers_cancelled(tmp_path: Path) -> None:
    log = tmp_path / "log"
    session = await _session(tmp_path, 0.5, log)
    sink = _AskingSink()
    asked = {"toolCallId": "t1", "title": "Run it", "kind": "execute", "status": "pending"}
    try:
        await session.send_user_message(UserMessage(text="permission " + json.dumps(asked)), sink)
        # the agent's answer is logged once it has been given
        for _ in range(500):
            if "permission_reply" in log.read_text():
                break
            await asyncio.sleep(0.01)
    finally:
        await session.aclose()
    assert sink.asked.is_set()
    assert sink.withdrawn
    [reply] = [
        json.loads(line)["params"]
        for line in log.read_text().splitlines()
        if json.loads(line)["method"] == "permission_reply"
    ]
    assert reply == {"outcome": {"outcome": "cancelled"}}
    assert next(e for e in sink.events if e[0] == "failed")[2] == "acp.turnTimeout"


async def test_a_prompt_done_at_the_deadline_is_used_not_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "log"
    session = await _session(tmp_path, 30, log)
    real_wait = asyncio.wait

    async def timer_fired_after_the_prompt_finished(
        tasks: Any, timeout: Any = None, return_when: Any = asyncio.ALL_COMPLETED
    ) -> Any:
        await real_wait(tasks, return_when=asyncio.FIRST_COMPLETED)  # the prompt completes ...
        return set(), set(tasks)  # ... but the wait reports the timeout

    monkeypatch.setattr("ahp_host_acp.provider.asyncio.wait", timer_fired_after_the_prompt_finished)
    try:
        sink = await _turn(session, "hello")
    finally:
        await session.aclose()
    assert not [e for e in sink.events if e[0] == "failed"]
    assert "session/cancel" not in _methods(log)


async def test_one_deadline_covers_the_follow_ups(tmp_path: Path) -> None:
    session = await _session(tmp_path, 1.5, tmp_path / "log")
    release = tmp_path / "release"
    sink = RecordingSink()
    turn = asyncio.create_task(session.send_user_message(UserMessage(text=f"held {release}"), sink))
    try:
        while "ready" not in "".join(str(e[1]) for e in sink.events if e[0] == "text"):
            await asyncio.sleep(0.01)
        # a follow-up that would keep the turn going past the deadline on its own
        assert await session.steer("ahp-chat:/1", UserMessage(text="slow", chat_uri="ahp-chat:/1"))
        await asyncio.sleep(1.0)
        release.write_text("go")  # the first prompt ends inside the deadline; "slow" never does
        await asyncio.wait_for(turn, timeout=10)
    finally:
        await session.aclose()
    failed = [e for e in sink.events if e[0] == "failed"]
    assert [e[2] for e in failed] == ["acp.turnTimeout"]
